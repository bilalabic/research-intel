"""Wave 3 tests for ASReview-style leak-free active-learning priority screening & SAFE stopping.

Covers backlog items R23-054 and R23-060:
- Pure NumPy/SciPy bilingual TR/EN TF-IDF CSR matrix builder (zero scikit-learn, zero LLM)
- Three-stage deterministic active-learning ranker (Rubric Cosine -> Dynamic CNB -> L2 LogReg)
- Critical Slot A<->B isolation invariant (0% cross-slot leakage, exact batch & order parity)
- Active-learning lift (WSS@95 > 0.50 on synthetic bilingual TR/EN corpus)
- SAFE 4-criterion tracker & Callaghan-Muller-Hansen (2020) hypergeometric stopping telemetry
- End-to-end CLI `ri screen prepare --prioritize --json` and `ri screen stats --json`
"""

from __future__ import annotations

import inspect
import json
import math
import random
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from scipy import optimize
from scipy.stats import hypergeom

from research_intel.audit import priority_screening as ps_mod
from research_intel.audit import screening as screening_mod
from research_intel.audit.priority_screening import (
    PHASE_COLD_START,
    PHASE_EARLY_CNB,
    PHASE_MATURE_LOGREG,
    VALID_RANKERS,
    BilingualTfidfVectorizer,
    WeightedDocument,
    _logreg_loss_and_grad,
    build_tfidf_matrix,
    compute_stopping_telemetry,
    extract_bilingual_features,
    hypergeometric_stopping_p_value,
    hypergeometric_window_min_p_value,
    rank_screening_candidates,
    score_complement_nb,
    score_l2_logreg,
    select_ranker_model,
)
from research_intel.audit.screening import (
    ScreeningError,
    init_rubric,
    prepare_screening,
    record_screening,
    resolve_screening,
    screening_packets_dir,
    screening_stats,
)
from research_intel.cli.app import main as cli_main
from research_intel.core.io_utils import read_json, write_json
from research_intel.core.workspace import Workspace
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
from research_intel.schemas.common import (
    SCHEMA_VERSION,
    EvidenceTier,
    ExitCode,
    VerificationStatus,
)


def _run_cli_json(
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
) -> tuple[int, dict[str, Any]]:
    code = cli_main(argv)
    captured = capsys.readouterr()
    return code, json.loads(captured.out)


def _make_source(
    source_id: str,
    citekey: str,
    title: str,
    abstract: str,
    *,
    venue: str = "Journal of Clinical Informatics",
    lifecycle: str = "verified",
    tier: EvidenceTier = EvidenceTier.L2_ABSTRACT_ONLY,
    tags: list[str] | None = None,
) -> SourceRecord:
    return SourceRecord(
        source_id=source_id,
        citekey=citekey,
        csl=CslItem(
            id=citekey,
            type="article-journal",
            title=title,
            author=[CslAuthor(family="Yilmaz", given="A.")],
            issued=CslIssued(date_parts=[[2025]]),
            container_title=venue,
            abstract=abstract,
        ),
        identifiers=SourceIdentifiers(doi=f"10.1000/{citekey.lower()}"),
        evidence_tier=tier,
        lifecycle_status=lifecycle,  # type: ignore[arg-type]
        verification=SourceVerification(status=VerificationStatus.VERIFIED),
        files=SourceFiles(ingest_method="abstract_only"),
        tags=list(tags or []),
    )


def _sepsis_rubric() -> dict[str, Any]:
    return {
        "rubric_id": "sepsis-icu-al",
        "rubric_version": "1.0.0",
        "framework": "PICO",
        "research_question": (
            "Can machine learning and deep learning clinical decision support models predict "
            "early sepsis and septic shock in intensive care units (yogun bakim sepsis tahmini)?"
        ),
        "criteria": [
            {
                "criterion_id": "pop-icu",
                "element": "Population",
                "include": (
                    "Adult or pediatric intensive care unit (ICU / yogun bakim) patients monitored "
                    "for sepsis or septic shock."
                ),
                "exclude": "Photovoltaic microgrids, battery degradation, or elementary reading.",
                "exclusion_reason_code": "wrong_population_sample",
            },
            {
                "criterion_id": "int-ml",
                "element": "Intervention",
                "include": (
                    "Machine learning, deep learning, or artificial intelligence early warning "
                    "prediction and risk scoring algorithms (makine ogrenmesi yapay zeka)."
                ),
                "exclude": "Pure wet-lab antibiotic pharmacokinetics or mouse cytokine models.",
                "exclusion_reason_code": "wrong_intervention_phenomenon",
            },
        ],
    }


def _build_bilingual_corpus(seed: int = 2026) -> list[dict[str, Any]]:
    """Deterministic 200-paper bilingual TR/EN screening corpus (15 relevant, 185 distractors)."""
    rng = random.Random(seed)
    records: list[dict[str, Any]] = []

    en_rel = [
        (
            "Real-Time Machine Learning Early Warning System for ICU Sepsis Prediction",
            "Gradient-boosted machine learning using continuous ICU vital signs and lactate "
            "predicted sepsis onset six hours before clinical diagnosis across 4,200 admissions.",
        ),
        (
            "Deep Learning Clinical Decision Support for Early Septic Shock Detection in ICU",
            "A temporal neural network trained on hourly hemodynamic and lactate streams "
            "generated early warning alerts for septic shock in adult ICU cohorts (AUROC 0.89).",
        ),
        (
            "Prospective Validation of an Automated Sepsis Risk Scoring Algorithm in Surgical ICU",
            "Integrating EHR vitals into a predictive machine learning decision support tool "
            "accelerated antibiotic initiation for bloodstream sepsis by 2.4 hours.",
        ),
        (
            "Explainable AI Prediction of Sepsis Onset From Multimodal Intensive Care Monitoring",
            "SHAP-attributed machine learning risk scores forecasted ICU sepsis progression "
            "four hours ahead using heart rate variability and respiratory rate.",
        ),
        (
            "Federated Machine Learning Models for Cross-Hospital Early Sepsis Alerting in ICUs",
            "Multi-center intensive care units trained federated predictive models that improved "
            "early sepsis detection sensitivity across five tertiary hospitals.",
        ),
        (
            "Continuous Vital-Sign Transformers for Early Recognition of ICU Sepsis Deterioration",
            "Self-attention models ingesting bedside ICU telemetry predicted sepsis and organ "
            "dysfunction eight hours before SOFA score escalation.",
        ),
        (
            "Calibrated Machine Learning Triage for Neonatal and Adult ICU Sepsis Surveillance",
            "Real-time predictive scoring integrated into clinical decision support reduced false "
            "sepsis alarms by 38 percent while maintaining 91 percent sensitivity.",
        ),
        (
            "Supervised Predictive Alerts for Hemodynamic Instability in ICU Sepsis",
            "A clinical decision support pipeline predicted septic shock onset in intensive care "
            "patients using arterial pressure waveforms and procalcitonin trends.",
        ),
    ]
    tr_rel = [
        (
            "Yoğun Bakımda Sepsis Erken Uyarısı İçin Makine Öğrenmesi Karar Destek Sistemi",
            "Erişkin yoğun bakım ünitesinde saatlik yaşamsal bulgular ve laktat verileriyle "
            "eğitilen makine öğrenmesi modeli sepsis başlangıcını altı saat önceden tahmin etti.",
        ),
        (
            "Derin Öğrenme ile Septik Şok Risk Skoru Kestirimi ve Hemodinamik İzlem",
            "Çok merkezli yoğun bakım kayıtlarında zamansal yapay zekâ ağı septik şok gelişimini "
            "yüksek duyarlılıkla öngörmüş ve erken antibiyotik başlama süresini kısaltmıştır.",
        ),
        (
            "Yoğun Bakım Hastalarında Sepsis Öngörüsü İçin Açıklanabilir Yapay Zekâ Modeli",
            "Elektronik sağlık kayıtlarından elde edilen yaşamsal bulgu dizileriyle çalışan "
            "klinik karar destek algoritması sepsis tanısını klinik belirtilerden önce yakaladı.",
        ),
        (
            "Gerçek Zamanlı Yaşamsal Bulgularla Yoğun Bakım Sepsisi Erken Tahmin Algoritması",
            "Kalp atım hızı değişkenliği ve organ yetmezliği belirteçlerini birleştiren makine "
            "öğrenmesi sistemi yoğun bakımda sepsis riskini dört saat önceden bildirmiştir.",
        ),
        (
            "Üçüncü Basamak Yoğun Bakım Ünitelerinde Yapay Zekâ Destekli Sepsis Erken Uyarı",
            "Prospektif klinik karar destek uygulaması hemodinamik dalgalanmaları izleyerek "
            "sepsis ve septik şok öngörüsünde yanlış alarm oranını anlamlı ölçüde düşürmüştür.",
        ),
        (
            "Çok Değişkenli Zaman Serisi Makine Öğrenmesi ile Yoğun Bakımda Sepsis Taraması",
            "Laboratuvar biyobelirteçleri ve başucu monitör verileriyle kalibre edilen yapay zekâ "
            "risk skoru yoğun bakım sepsisi erken tanısında 0.88 AUROC başarımına ulaşmıştır.",
        ),
        (
            "Klinik Karar Destek Sistemlerinde Derin Öğrenme ile Pediatrik Yoğun Bakım Sepsisi",
            "Pediatrik yoğun bakım hastalarında yaşamsal bulgular üzerinden çalışan erken uyarı "
            "yapay zekâ modeli sepsis ilerlemesini beş saat önceden kestirmiştir.",
        ),
    ]

    for idx, (title, abstract) in enumerate(en_rel):
        records.append(
            {"id": f"src-rel-en-{idx:03d}", "label": 1, "title": title, "abstract": abstract}
        )
    for idx, (title, abstract) in enumerate(tr_rel):
        records.append(
            {"id": f"src-rel-tr-{idx:03d}", "label": 1, "title": title, "abstract": abstract}
        )

    strata: list[tuple[str, int, list[tuple[str, str]], list[tuple[str, str]]]] = [
        (
            "icu",
            55,
            [
                (
                    "Delirium Prevention Protocols in Adult Intensive Care Units",
                    "Sedation interruption and mobility bundles reduced ICU delirium duration.",
                ),
                (
                    "Mechanical Ventilation Weaning Criteria in ARDS",
                    "Lung-protective tidal volumes improved extubation success in critical care.",
                ),
                (
                    "Enteral Nutrition Timing and Glycemic Control in Critically Ill Trauma",
                    "Early enteral feeding stabilized glycemic variability during ICU stays.",
                ),
            ],
            [
                (
                    "Yoğun Bakım Ünitelerinde Deliryum Önleme ve Erken Mobilizasyon Protokolleri",
                    "Sedasyon azaltımı ve hemşirelik izlem paketleri yatış süresini kısalttı.",
                ),
                (
                    "Akut Solunum Sıkıntısı Sendromunda Mekanik Ventilasyon Ayırma Kriterleri",
                    "Akciğer koruyucu basınç ayarları yoğun bakım ekstübasyon başarısını artırdı.",
                ),
            ],
        ),
        (
            "ai",
            55,
            [
                (
                    "Deep Learning Convolutional Networks for Mammography Breast Cancer Screening",
                    "Radiology trials evaluated CNNs for early microcalcification detection.",
                ),
                (
                    "Machine Learning Clinical Decision Support for Diabetic Retinopathy Grading",
                    "Automated fundus image classification improved ophthalmology referral.",
                ),
                (
                    "Transformer Language Models for Automated Radiology Report Summarization",
                    "Pretrained encoders generated impression sections from chest radiographs.",
                ),
            ],
            [
                (
                    "Mamografi Görüntülerinde Derin Öğrenme ile Meme Kanseri Erken Taraması",
                    "Yapay zekâ tabanlı evrişimli ağlar radyoloji tanı duyarlılığını destekledi.",
                ),
                (
                    "Diyabetik Retinopati Sınıflandırmasında Makine Öğrenmesi Karar Destek Aracı",
                    "Fundus görüntülerinde otomatik lezyon tespiti taramalarda başarı sağladı.",
                ),
            ],
        ),
        (
            "sep",
            40,
            [
                (
                    "Pharmacokinetics of Meropenem Extended Infusion in Severe Sepsis",
                    "Therapeutic drug monitoring compared continuous beta-lactam dosing.",
                ),
                (
                    "Cytokine Storm and Endothelial Glycocalyx Degradation in Murine Sepsis",
                    "Mouse puncture models revealed IL-6 and TNF-alpha vascular leakage.",
                ),
            ],
            [
                (
                    "Sepsiste Geniş Spektrumlu Antibiyotik Farmakokinetiği ve Direnç Profilleri",
                    "Kan kültürü izolatlarında karbapenem direnci laboratuvarda karşılaştırıldı.",
                ),
                (
                    "Septik Şok Sıvı Resüsitasyonunda Dengeli Kristalloid ve Albümin",
                    "İntravenöz sıvı seçiminin asit-baz dengesi üzerindeki etkileri incelendi.",
                ),
            ],
        ),
        (
            "gen",
            35,
            [
                (
                    "Photovoltaic Microgrid Battery Degradation Modeling Under Seasonal Irradiance",
                    "Electrochemical impedance tracked lithium-iron-phosphate capacity fade.",
                ),
                (
                    "Systematic Review of Gamified Mobile Applications in Undergraduate Statistics",
                    "Student engagement improved modestly across twelve classroom experiments.",
                ),
            ],
            [
                (
                    "İlköğretim Öğrencilerinde Kitap Okuma Alışkanlıkları ve Anlama Becerileri",
                    "Sınıf içi okuma etkinlikleri kelime dağarcığı ve anlama puanlarını yükseltti.",
                ),
                (
                    "Yenilenebilir Enerji Şebekelerinde Rüzgar Tahmini ve Depolama Planlaması",
                    "Bölgesel meteoroloji verileriyle enerji üretim dengesizliği analiz edildi.",
                ),
            ],
        ),
    ]
    variants = [
        "Cohort A (n=180).",
        "Multicenter trial B (n=420).",
        "Observational registry C (n=650).",
        "Pilot study D (n=95).",
    ]
    for prefix, count, en_pool, tr_pool in strata:
        for i in range(count):
            is_tr = i % 2 == 1
            pool = tr_pool if is_tr else en_pool
            title, body = pool[i % len(pool)]
            suffix = variants[(i + rng.randint(0, 3)) % len(variants)]
            records.append(
                {
                    "id": f"src-irr-{prefix}-{i:03d}",
                    "label": 0,
                    "title": f"{title} ({prefix} {i})",
                    "abstract": f"{body} {suffix}",
                }
            )
    rng.shuffle(records)
    assert len(records) == 200
    assert sum(int(r["label"]) for r in records) == 15
    return records


def _compute_wss95_and_rrf(order: list[int], labels: np.ndarray) -> tuple[float, float]:
    n = len(order)
    total_pos = int(np.sum(labels))
    target_95 = math.ceil(0.95 * total_pos)
    found = 0
    t_95 = n
    rrf20_n = max(1, int(round(0.20 * n)))
    found_20 = 0
    for step, idx in enumerate(order, start=1):
        if labels[idx] == 1:
            found += 1
            if found == target_95:
                t_95 = step
        if step == rrf20_n:
            found_20 = found
    wss95 = ((n - t_95) / n) - 0.05
    return wss95, found_20 / total_pos


def _commit_slot(
    ws: Workspace,
    prep: dict[str, Any],
    *,
    screener_id: str,
    decisions: Mapping[str, tuple[str, str | None]],
) -> dict[str, Any]:
    votes: list[dict[str, Any]] = []
    for sid in prep["source_ids"]:
        dec, reason = decisions[sid]
        entry: dict[str, Any] = {"source_id": sid, "decision": dec}
        if dec == "exclude":
            entry["exclusion_reason"] = reason or "wrong_intervention_phenomenon"
        votes.append(entry)
    return record_screening(
        ws,
        {
            "batch_id": prep["batch_id"],
            "slot": prep["slot"],
            "batch_sha256": prep["batch_sha256"],
            "screener_id": screener_id,
            "screener_kind": "human",
            "votes": votes,
        },
    )


# ---------------------------------------------------------------------------
# 1. Static invariants & bilingual TF-IDF CSR builder
# ---------------------------------------------------------------------------


def test_invariants_zero_sklearn_zero_llm_schema_v2() -> None:
    src_text = inspect.getsource(ps_mod)
    assert "sklearn" not in src_text
    assert "scikit" not in src_text.lower() or "zero ``scikit-learn``" in src_text.lower()
    assert "import openai" not in src_text
    assert "import anthropic" not in src_text
    assert "trAIce" not in src_text
    assert "trAIce" not in inspect.getsource(screening_mod)
    assert SCHEMA_VERSION == "2.0.0"
    assert VALID_RANKERS == screening_mod._VALID_RANKERS


def test_bilingual_tfidf_builder_turkish_folding_stemming_and_norms() -> None:
    feats_tr = extract_bilingual_features("Yoğun Bakımda Sepsisi Tahminleri")
    feats_ascii = extract_bilingual_features("yogun bakimda sepsis tahmini")
    # Turkish folding + stem_tr_en + char 4-grams create rich overlap across inflections/diacritics
    assert "w:yogun" in feats_tr and "w:yogun" in feats_ascii
    assert "s:bakim" in feats_tr and "s:bakim" in feats_ascii
    assert "g4:seps" in feats_tr and "g4:seps" in feats_ascii
    assert "b:yogun_bakimda" in feats_tr and "b:yogun_bakimda" in feats_ascii

    texts = [
        "Yoğun Bakımda Sepsis Erken Tahmin Algoritması",
        "Machine Learning Prediction of ICU Sepsis Onset",
        "   !!!   ",  # empty after tokenization
    ]
    X, vec = build_tfidf_matrix(texts, min_df=1)
    assert X.shape[0] == 3
    assert X.shape[1] == len(vec.vocab) > 0
    # Dense alphabetical indexing 0..V-1
    assert list(vec.vocab.keys()) == sorted(vec.vocab.keys())
    assert list(vec.vocab.values()) == list(range(len(vec.vocab)))
    # Exact unit L2 norm on non-empty rows, zero norm on empty row
    row_norms = np.sqrt(np.asarray(X.multiply(X).sum(axis=1)).ravel())
    assert row_norms[0] == pytest.approx(1.0, abs=1e-12)
    assert row_norms[1] == pytest.approx(1.0, abs=1e-12)
    assert row_norms[2] == pytest.approx(0.0, abs=1e-12)

    # Empty corpus / all-punctuation corpus degrades cleanly to 0 columns
    X_empty, vec_empty = build_tfidf_matrix(["...", "---"])
    assert X_empty.shape == (2, 0)
    assert vec_empty.vocab == {}

    # Weighted documents: title match (2.0x) beats venue-only match (0.5x)
    docs = [
        WeightedDocument("src-title", title="Sepsis Prediction Model", abstract="Clinical study."),
        WeightedDocument(
            "src-venue",
            title="Clinical Study",
            abstract="General ward.",
            venue="Sepsis Prediction Model",
        ),
    ]
    wvec = BilingualTfidfVectorizer(min_df=1)
    Xw = wvec.fit_transform_documents(docs)
    q = wvec.transform_weighted_fields([("Sepsis Prediction Model", 1.0)])
    sims = np.asarray(Xw @ np.asarray(q.toarray()).ravel()).ravel()
    assert sims[0] > sims[1]


# ---------------------------------------------------------------------------
# 2. Zero Slot A<->B leakage & exact deterministic parity
# ---------------------------------------------------------------------------


def test_zero_slot_ab_leakage_and_exact_deterministic_parity(tmp_path: Path) -> None:
    ws = Workspace.init_workspace(
        tmp_path / "ws-leak-free",
        pack_id="literature-review",
        locale="en",
        title="ICU Sepsis Review",
    )
    corpus = _build_bilingual_corpus(seed=2026)[:24]
    sources = [
        _make_source(r["id"], f"Ref{idx:03d}2025", r["title"], r["abstract"])
        for idx, r in enumerate(corpus)
    ]
    label_by_id = {r["id"]: int(r["label"]) for r in corpus}
    ws.save_catalog(SourceCatalog(sources=sources))
    init_rubric(ws, _sepsis_rubric())

    # 1. Slot A prepares Batch 1 (cold-start rubric) and commits BEFORE Slot B prepares!
    prep_a1 = prepare_screening(
        ws, stage="title_abstract", slot="a", batch_size=6, prioritize=True, ranker="auto"
    )
    assert prep_a1["prioritized"] is True
    assert prep_a1["prioritization"]["effective_ranker"] == "rubric"
    assert prep_a1["prioritization"]["phase"] == PHASE_COLD_START
    assert prep_a1["prioritization"]["leak_free_consensus_only"] is True
    assert prep_a1["prioritization"]["training_counts"]["total_finalized"] == 0

    # Verify written packet is strictly isolated (no scores, no votes!)
    pkt_a1 = read_json(screening_packets_dir(ws) / f"{prep_a1['batch_id']}-a.json")
    assert "scores" not in pkt_a1
    assert "votes" not in pkt_a1
    assert "prioritization" not in pkt_a1
    assert [it["source_id"] for it in pkt_a1["items"]] == prep_a1["source_ids"]

    # Commit Slot A votes (mix of include and exclude) while Slot B has NOT even called prepare yet!
    a1_decisions = {
        sid: ("include", None) if idx < 3 else ("exclude", "wrong_intervention_phenomenon")
        for idx, sid in enumerate(prep_a1["source_ids"])
    }
    _commit_slot(ws, prep_a1, screener_id="rev-a", decisions=a1_decisions)

    # 2. Now Slot B prepares Batch 1: MUST ignore Slot A pending votes -> IDENTICAL batch!
    prep_b1 = prepare_screening(
        ws, stage="title_abstract", slot="b", batch_size=6, prioritize=True, ranker="auto"
    )
    assert prep_b1["batch_id"] == prep_a1["batch_id"]
    assert prep_b1["source_ids"] == prep_a1["source_ids"]
    assert prep_b1["prioritization"]["effective_ranker"] == "rubric"
    assert prep_b1["prioritization"]["training_counts"]["total_finalized"] == 0
    assert prep_b1["prioritization"]["scores"] == prep_a1["prioritization"]["scores"]

    # 3. Slot B commits Batch 1 creating: 1 agreed include, 2 agreed excludes, 3 conflicts!
    sids_1 = prep_b1["source_ids"]
    b1_decisions = {
        sids_1[0]: ("include", None),  # agreed include
        sids_1[1]: ("exclude", "wrong_population_sample"),  # conflict (A=inc, B=exc)
        sids_1[2]: ("uncertain", None),  # conflict (A=inc, B=unc)
        sids_1[3]: ("exclude", "wrong_intervention_phenomenon"),  # agreed exclude
        sids_1[4]: ("exclude", "wrong_intervention_phenomenon"),  # agreed exclude
        sids_1[5]: ("include", None),  # conflict (A=exc, B=inc)
    }
    _commit_slot(ws, prep_b1, screener_id="rev-b", decisions=b1_decisions)

    # 4. Batch 2: Slot A prepares AND commits Batch 2 AND even prepares Batch 3 before Slot B!
    prep_a2 = prepare_screening(
        ws, stage="title_abstract", slot="a", batch_size=6, prioritize=True, ranker="auto"
    )
    assert prep_a2["prioritization"]["effective_ranker"] == "cnb"
    assert prep_a2["prioritization"]["phase"] == PHASE_EARLY_CNB
    # Strictly 3 finalized consensus records (1 include, 2 exclude); 3 conflicts MUST be excluded!
    assert prep_a2["prioritization"]["training_counts"] == {
        "final_included": 1,
        "final_excluded": 2,
        "total_finalized": 3,
    }
    a2_decisions = {
        sid: ("include", None) if label_by_id[sid] == 1 else ("exclude", "wrong_population_sample")
        for sid in prep_a2["source_ids"]
    }
    _commit_slot(ws, prep_a2, screener_id="rev-a", decisions=a2_decisions)
    # Slot A races ahead to Batch 3!
    prep_a3 = prepare_screening(
        ws, stage="title_abstract", slot="a", batch_size=6, prioritize=True, ranker="auto"
    )
    assert set(prep_a3["source_ids"]).isdisjoint(set(prep_a2["source_ids"]))

    # Slot B prepares Batch 2 AFTER Slot A already committed Batch 2 & prepared Batch 3 -> 0% drift!
    prep_b2 = prepare_screening(
        ws, stage="title_abstract", slot="b", batch_size=6, prioritize=True, ranker="auto"
    )
    assert prep_b2["batch_id"] == prep_a2["batch_id"]
    assert prep_b2["source_ids"] == prep_a2["source_ids"]
    assert prep_b2["prioritization"]["scores"] == prep_a2["prioritization"]["scores"]
    assert prep_b2["prioritization"]["training_counts"] == {
        "final_included": 1,
        "final_excluded": 2,
        "total_finalized": 3,
    }

    # 5. Human resolves one conflict from Batch 1 -> enters training symmetrically for next batch
    resolve_screening(
        ws,
        {
            "resolutions": [
                {
                    "source_id": sids_1[1],
                    "stage": "title_abstract",
                    "final_decision": "include",
                    "resolver_kind": "human",
                    "resolver_id": "pi-human",
                    "rationale": "Matches ICU sepsis ML inclusion criteria.",
                }
            ]
        },
    )
    # Commit Slot B on Batch 2 so both slots advance cleanly to Batch 3
    _commit_slot(ws, prep_b2, screener_id="rev-b", decisions=a2_decisions)
    prep_a_next = prepare_screening(
        ws, stage="title_abstract", slot="a", batch_size=6, prioritize=True, ranker="auto"
    )
    prep_b_next = prepare_screening(
        ws, stage="title_abstract", slot="b", batch_size=6, prioritize=True, ranker="auto"
    )
    assert prep_a_next["batch_id"] == prep_b_next["batch_id"]
    assert prep_a_next["source_ids"] == prep_b_next["source_ids"]
    assert prep_a_next["prioritization"]["training_counts"]["total_finalized"] == 10


def test_deterministic_source_id_tie_breaking_and_order_invariance() -> None:
    # Identical texts must tie-break strictly by ascending source_id regardless of input order.
    docs_a = [
        WeightedDocument("src-z-003", "Identical ICU Sepsis ML Study", "Predicts sepsis early."),
        WeightedDocument("src-a-001", "Identical ICU Sepsis ML Study", "Predicts sepsis early."),
        WeightedDocument("src-m-002", "Identical ICU Sepsis ML Study", "Predicts sepsis early."),
        WeightedDocument("src-off-004", "Solar Battery Degradation", "Lithium iron phosphate."),
    ]
    docs_b = list(reversed(docs_a))
    res_a = rank_screening_candidates(
        pool_documents=docs_a,
        candidate_ids=["src-z-003", "src-m-002", "src-a-001", "src-off-004"],
        consensus_labels={"src-z-003": "pending", "src-m-002": "uncertain"},  # MUST be ignored!
        rubric_positive_fields=[("ICU sepsis machine learning early prediction", 2.0)],
        rubric_negative_fields=[("solar battery lithium degradation", 1.0)],
        ranker="auto",
    )
    res_b = rank_screening_candidates(
        pool_documents=docs_b,
        candidate_ids=["src-off-004", "src-a-001", "src-z-003", "src-m-002"],
        consensus_labels={},
        rubric_positive_fields=[("ICU sepsis machine learning early prediction", 2.0)],
        rubric_negative_fields=[("solar battery lithium degradation", 1.0)],
        ranker="auto",
    )
    assert [r.source_id for r in res_a.ranked] == [
        "src-a-001",
        "src-m-002",
        "src-z-003",
        "src-off-004",
    ]
    assert res_a.ranked == res_b.ranked
    assert res_a.n_train_total == 0
    assert res_a.ranked[0].score == res_a.ranked[1].score == res_a.ranked[2].score
    assert res_a.ranked[0].score > res_a.ranked[3].score


# ---------------------------------------------------------------------------
# 3. Cold-start rubric ranking, CNB active-learning lift (WSS@95 > 0.50), LogReg switch
# ---------------------------------------------------------------------------


def test_cold_start_rubric_ranking_and_active_learning_lift_bilingual_corpus() -> None:
    corpus = _build_bilingual_corpus(seed=2026)
    docs = [
        WeightedDocument(r["id"], title=r["title"], abstract=r["abstract"]) for r in corpus
    ]
    labels = np.asarray([int(r["label"]) for r in corpus], dtype=np.int32)
    label_map = {r["id"]: int(r["label"]) for r in corpus}
    rubric = _sepsis_rubric()

    # 1. Cold-start rubric cosine lifts relevant bilingual TR/EN papers strongly into the top 25
    pos_fields = [(rubric["research_question"], 2.0)] + [
        (c["include"], 1.5) for c in rubric["criteria"]
    ]
    neg_fields = [(c["exclude"], 1.0) for c in rubric["criteria"] if c.get("exclude")]
    cold_res = rank_screening_candidates(
        pool_documents=docs,
        candidate_ids=[d.source_id for d in docs],
        consensus_labels={},
        rubric_positive_fields=pos_fields,
        rubric_negative_fields=neg_fields,
        ranker="auto",
    )
    assert cold_res.effective_ranker == "rubric"
    assert cold_res.phase == PHASE_COLD_START
    top7_rel = sum(label_map[entry.source_id] for entry in cold_res.ranked[:7])
    top50_rel = sum(label_map[entry.source_id] for entry in cold_res.ranked[:50])
    assert top7_rel >= 6, f"Expected >= 6/7 relevant in cold-start top 7, got {top7_rel}"
    assert top50_rel >= 13, f"Expected >= 13/15 bilingual relevant in top 50, got {top50_rel}"

    # Explicit cnb/logreg at cold start gracefully falls back to rubric with reason
    fb_cnb = rank_screening_candidates(
        pool_documents=docs,
        candidate_ids=[d.source_id for d in docs],
        consensus_labels={corpus[0]["id"]: "include"},  # 0 excludes
        rubric_positive_fields=pos_fields,
        ranker="cnb",
    )
    assert fb_cnb.effective_ranker == "rubric"
    assert fb_cnb.fallback_reason == "insufficient_finalized_classes_for_cnb"

    # 2. Active-learning simulation on full 200-paper bilingual corpus: CNB & LogReg WSS@95 > 0.50
    vec = BilingualTfidfVectorizer()
    X = vec.fit_transform_documents(docs)
    pos_indices = [i for i, y in enumerate(labels) if y == 1]
    neg_indices = [i for i, y in enumerate(labels) if y == 0]

    for model_name, scorer in (("cnb", score_complement_nb), ("logreg", score_l2_logreg)):
        wss_list: list[float] = []
        rrf_list: list[float] = []
        for seed_idx in (0, 7, 10):  # covers both EN and TR initial positive priors
            p0 = pos_indices[seed_idx]
            n0 = neg_indices[(seed_idx * 13) % len(neg_indices)]
            labeled = [p0, n0]
            lset = set(labeled)
            unlabeled = [i for i in range(len(labels)) if i not in lset]
            found = 1
            while unlabeled and found < 15:
                sc = scorer(X[labeled], labels[labeled], X[unlabeled])
                best_pos = int(np.argmax(sc))
                picked = unlabeled.pop(best_pos)
                labeled.append(picked)
                if labels[picked] == 1:
                    found += 1
            wss95, rrf20 = _compute_wss95_and_rrf(labeled + unlabeled, labels)
            wss_list.append(wss95)
            rrf_list.append(rrf20)
        assert min(wss_list) > 0.50, (model_name, wss_list)
        assert min(rrf_list) >= 0.85, (model_name, rrf_list)


def test_logreg_analytic_gradient_exactness_and_safe_phase3_switch(tmp_path: Path) -> None:
    # 1. Verify exact analytic gradient of _logreg_loss_and_grad via finite differences
    rng = np.random.default_rng(123)
    X_dense = rng.normal(size=(12, 8))
    X_sp = BilingualTfidfVectorizer(min_df=1).fit_transform_texts(
        [
            "icu sepsis machine learning prediction",
            "yogun bakim sepsis yapay zeka tahmini",
            "deep learning septic shock hemodynamic",
            "delirium sedation mechanical ventilation",
            "mammography breast cancer radiology cnn",
            "photovoltaic microgrid battery lithium",
        ]
    )
    assert X_dense.shape == (12, 8)
    y_f = np.array([1.0, 1.0, 1.0, 0.0, 0.0, 0.0], dtype=np.float64)
    sample_w = np.array([1.0, 1.0, 1.0, 1.0, 1.0, 1.0], dtype=np.float64)
    lam = 0.25
    probe = rng.normal(scale=0.3, size=X_sp.shape[1] + 1)
    grad_err = optimize.check_grad(
        lambda p: _logreg_loss_and_grad(p, X_sp, y_f, sample_w, lam)[0],
        lambda p: _logreg_loss_and_grad(p, X_sp, y_f, sample_w, lam)[1],
        probe,
    )
    assert grad_err < 1e-6, f"Analytic gradient mismatch: {grad_err}"

    # 2. Verify exact 3-stage selection thresholds
    assert select_ranker_model("auto", n_included=0, n_excluded=0)[:2] == (
        "rubric",
        PHASE_COLD_START,
    )
    assert select_ranker_model("auto", n_included=12, n_excluded=0)[:2] == (
        "rubric",
        PHASE_COLD_START,
    )
    assert select_ranker_model("auto", n_included=1, n_excluded=1)[:2] == ("cnb", PHASE_EARLY_CNB)
    assert select_ranker_model("auto", n_included=9, n_excluded=50)[:2] == ("cnb", PHASE_EARLY_CNB)
    assert select_ranker_model("auto", n_included=10, n_excluded=39)[:2] == ("cnb", PHASE_EARLY_CNB)
    assert select_ranker_model("auto", n_included=10, n_excluded=40)[:2] == (
        "logreg",
        PHASE_MATURE_LOGREG,
    )
    assert select_ranker_model("logreg", n_included=1, n_excluded=1)[:2] == (
        "logreg",
        PHASE_MATURE_LOGREG,
    )
    assert select_ranker_model("rubric", n_included=20, n_excluded=80)[:2] == (
        "rubric",
        PHASE_COLD_START,
    )

    # 3. End-to-end transition from Phase 2 (CNB) -> Phase 3 (LogReg) at >=10 inc & >=50 total
    corpus = _build_bilingual_corpus(seed=2026)[:60]
    ws = Workspace.init_workspace(
        tmp_path / "ws-phase3", pack_id="literature-review", locale="en", title="Phase 3 Test"
    )
    sources = [
        _make_source(r["id"], f"P3Ref{idx:03d}", r["title"], r["abstract"])
        for idx, r in enumerate(corpus)
    ]
    ws.save_catalog(SourceCatalog(sources=sources))
    init_rubric(ws, _sepsis_rubric())

    # Screen 50 sources in one batch: 10 includes + 40 excludes
    p_a = prepare_screening(ws, stage="title_abstract", slot="a", batch_size=50, prioritize=True)
    p_b = prepare_screening(ws, stage="title_abstract", slot="b", batch_size=50, prioritize=True)
    assert p_a["source_ids"] == p_b["source_ids"]
    decisions_50 = {
        sid: ("include", None) if idx < 10 else ("exclude", "wrong_intervention_phenomenon")
        for idx, sid in enumerate(p_a["source_ids"])
    }
    _commit_slot(ws, p_a, screener_id="rev-a", decisions=decisions_50)
    _commit_slot(ws, p_b, screener_id="rev-b", decisions=decisions_50)

    # Next prioritized batch MUST automatically switch to SAFE Phase 3 LogReg!
    p_a_next = prepare_screening(
        ws, stage="title_abstract", slot="a", batch_size=5, prioritize=True, ranker="auto"
    )
    p_b_next = prepare_screening(
        ws, stage="title_abstract", slot="b", batch_size=5, prioritize=True, ranker="auto"
    )
    assert p_a_next["prioritization"]["effective_ranker"] == "logreg"
    assert p_a_next["prioritization"]["phase"] == PHASE_MATURE_LOGREG
    assert p_a_next["batch_id"] == p_b_next["batch_id"]
    assert p_a_next["source_ids"] == p_b_next["source_ids"]
    assert p_a_next["prioritization"]["scores"] == p_b_next["prioritization"]["scores"]


# ---------------------------------------------------------------------------
# 4. SAFE 4-Criterion Tracker & Callaghan-Muller-Hansen Hypergeometric Math
# ---------------------------------------------------------------------------


def test_hypergeometric_stopping_exactness_and_safe_criteria() -> None:
    # 1. Exact formula verification against scipy.stats.hypergeom.cdf
    # Pool=200, screened=160, inc=20, streak=100, target=0.95 -> k_missed=2, rem=40, M=140
    p_val, k_missed = hypergeometric_stopping_p_value(
        total_pool_size=200,
        screened_count=160,
        included_count=20,
        consecutive_irrelevant=100,
        target_recall=0.95,
    )
    expected = float(hypergeom.cdf(0, 140, 2, 100))
    assert k_missed == 2
    assert p_val == pytest.approx(expected, rel=1e-12, abs=1e-12)
    assert p_val == pytest.approx((40 / 140) * (39 / 139), rel=1e-12)

    # Exact integer boundary: 19 / 0.95 == 20.0 -> missing 1 gives 19/20 = 0.95 (meets target!),
    # so H0 (recall < 0.95) requires at least k_missed = 2 missed relevant papers!
    p_boundary, k_boundary = hypergeometric_stopping_p_value(
        total_pool_size=100,
        screened_count=80,
        included_count=19,
        consecutive_irrelevant=50,
        target_recall=0.95,
    )
    assert k_boundary == 2
    assert p_boundary == pytest.approx(float(hypergeom.cdf(0, 70, 2, 50)), rel=1e-12)

    # Zero includes found: 96 consecutive irrelevants out of 100 -> p = 4/100 = 0.04
    p_zero, k_zero = hypergeometric_stopping_p_value(
        total_pool_size=100,
        screened_count=96,
        included_count=0,
        consecutive_irrelevant=96,
        target_recall=0.95,
    )
    assert k_zero == 1
    assert p_zero == pytest.approx(0.04, rel=1e-12)

    # Remaining < k_missed -> impossible to fall below target_recall -> p = 0.0
    p_imp, _ = hypergeometric_stopping_p_value(
        total_pool_size=100,
        screened_count=99,
        included_count=20,
        consecutive_irrelevant=0,
        target_recall=0.95,
    )
    assert p_imp == 0.0

    # 2. Multi-window jump-point minimum equals brute-force exact minimum across all windows
    outcomes = [1, 1, 0, 1, 0, 0, 1, 0, 0, 0, 1] + [0] * 45
    win_res = hypergeometric_window_min_p_value(outcomes, total_pool_size=70, target_recall=0.95)
    n_scr = len(outcomes)
    rem = 70 - n_scr
    k_m = win_res["k_missed_h0"]
    brute_min = min(
        float(
            hypergeom.cdf(
                sum(outcomes[n_scr - nw :]),
                rem + nw,
                k_m + sum(outcomes[n_scr - nw :]),
                nw,
            )
        )
        for nw in range(1, n_scr + 1)
    )
    assert win_res["p_value"] == pytest.approx(brute_min, abs=1e-12)

    # 3. SAFE 4-criterion readiness tracker: advisory_stop_ready only when all 4 + hypergeom met
    # 160/180 screened, streak=140, rem=20 -> p = (20/160)*(19/159) = 0.0149 < 0.05
    seq_ready = [1] * 20 + [0] * 140
    tel_missing_key = compute_stopping_telemetry(
        finalized_outcomes=seq_ready,
        total_pool_size=180,
        finalized_included_ids=[f"src-rel-{i:02d}" for i in range(20)],
        key_source_ids=["src-rel-00", "src-key-missing"],
        target_recall=0.95,
    )
    assert tel_missing_key["advisory_only"] is True
    assert tel_missing_key["never_auto_excludes"] is True
    assert tel_missing_key["human_signoff_required"] is True
    assert tel_missing_key["hypergeometric"]["recall_stopping_criterion_met"] is True
    assert tel_missing_key["safe_criteria"]["key_papers_found"]["met"] is False
    assert tel_missing_key["safe_criteria"]["all_applicable_met"] is False
    assert tel_missing_key["status"] == "continue_screening"

    tel_ready = compute_stopping_telemetry(
        finalized_outcomes=seq_ready,
        total_pool_size=180,
        finalized_included_ids=[f"src-rel-{i:02d}" for i in range(20)],
        key_source_ids=["src-rel-00", "src-rel-01"],
        target_recall=0.95,
    )
    assert tel_ready["safe_criteria"]["min_screened_pct"]["met"] is True
    assert tel_ready["safe_criteria"]["consecutive_irrelevant"]["met"] is True
    assert tel_ready["safe_criteria"]["model_switched"]["met"] is True
    assert tel_ready["safe_criteria"]["key_papers_found"]["met"] is True
    assert tel_ready["safe_criteria"]["all_applicable_met"] is True
    assert tel_ready["status"] == "advisory_stop_ready"
    # Strictly RFC-8259 JSON serializable (no NaN/Inf)
    json.dumps(tel_ready, allow_nan=False)


# ---------------------------------------------------------------------------
# 5. Full-text stage prioritization, retracted guard & end-to-end CLI
# ---------------------------------------------------------------------------


def test_full_text_prioritization_and_retracted_exclusion(tmp_path: Path) -> None:
    ws = Workspace.init_workspace(
        tmp_path / "ws-ft", pack_id="literature-review", locale="en", title="FT Screening"
    )
    s1 = _make_source("src-ft-01", "FtOne2025", "Clinical Study A", "Short abstract.")
    s2 = _make_source("src-ft-02", "FtTwo2025", "Clinical Study B", "Short abstract.")
    s3 = _make_source("src-ft-03", "FtThree2025", "Clinical Study C", "Short abstract.")
    ws.save_catalog(SourceCatalog(sources=[s1, s2, s3]))
    init_rubric(ws, _sepsis_rubric())

    # Pass all 3 at title_abstract
    ta_a = prepare_screening(ws, stage="title_abstract", slot="a")
    ta_b = prepare_screening(ws, stage="title_abstract", slot="b")
    inc_all = {sid: ("include", None) for sid in ta_a["source_ids"]}
    _commit_slot(ws, ta_a, screener_id="rev-a", decisions=inc_all)
    _commit_slot(ws, ta_b, screener_id="rev-b", decisions=inc_all)

    # Retract s3 after TA, and write a rich ICU sepsis ML Methods excerpt for s2 only!
    cat = ws.load_catalog()
    rec3 = cat.get_by_id("src-ft-03")
    assert rec3 is not None
    rec3.lifecycle_status = "blocked_retracted"
    rec3.evidence_tier = EvidenceTier.RETRACTED_BLOCKED
    ws.save_catalog(cat)

    tmp_dir = ws.research_dir / "tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    write_json(
        tmp_dir / "src-ft-02.doc.json",
        {
            "sections": [
                {
                    "title": "Methods",
                    "text": (
                        "Adult intensive care unit (ICU) patients were monitored using a deep "
                        "learning machine learning sepsis early warning prediction model."
                    ),
                }
            ]
        },
    )
    write_json(
        tmp_dir / "src-ft-01.doc.json",
        {
            "sections": [
                {
                    "title": "Methods",
                    "text": "Photovoltaic microgrid battery degradation under seasonal irradiance.",
                }
            ]
        },
    )

    ft_a = prepare_screening(ws, stage="full_text", slot="a", prioritize=True)
    ft_b = prepare_screening(ws, stage="full_text", slot="b", prioritize=True)
    # Retracted s3 excluded; s2 ranked ahead of s1 via full-text Methods excerpt; cold-start rubric
    assert ft_a["source_ids"] == ["src-ft-02", "src-ft-01"]
    assert ft_b["source_ids"] == ["src-ft-02", "src-ft-01"]
    assert ft_a["prioritization"]["effective_ranker"] == "rubric"
    assert ft_a["prioritization"]["training_counts"]["total_finalized"] == 0


def test_cli_end_to_end_prepare_prioritize_and_stats_stopping_telemetry(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ws = Workspace.init_workspace(
        tmp_path / "ws-cli", pack_id="literature-review", locale="tr", title="Sepsis Tarama"
    )
    corpus = _build_bilingual_corpus(seed=2026)[:16]
    sources = [
        _make_source(
            r["id"],
            f"CliRef{idx:03d}",
            r["title"],
            r["abstract"],
            tags=["key_paper"] if r["label"] == 1 and idx < 6 else [],
        )
        for idx, r in enumerate(corpus)
    ]
    ws.save_catalog(SourceCatalog(sources=sources))
    rubric_file = tmp_path / "rubric.json"
    write_json(rubric_file, _sepsis_rubric())

    code_init, env_init = _run_cli_json(
        capsys,
        [
            "screen",
            "init-rubric",
            "--input",
            str(rubric_file),
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert code_init == int(ExitCode.OK), env_init

    # 1. CLI `ri screen prepare --prioritize --ranker auto --json` for Slot A & Slot B
    code_a, env_a = _run_cli_json(
        capsys,
        [
            "screen",
            "prepare",
            "--stage",
            "title_abstract",
            "--slot",
            "a",
            "--batch-size",
            "5",
            "--prioritize",
            "--ranker",
            "auto",
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert code_a == int(ExitCode.OK), env_a
    assert env_a["data"]["prioritized"] is True
    assert env_a["data"]["prioritization"]["effective_ranker"] == "rubric"

    # Commit Slot A votes via CLI before Slot B prepares -> verify 0% leakage over CLI too!
    votes_a_file = tmp_path / "votes_a.json"
    sids_batch = env_a["data"]["source_ids"]
    write_json(
        votes_a_file,
        {
            "batch_id": env_a["data"]["batch_id"],
            "slot": "a",
            "batch_sha256": env_a["data"]["batch_sha256"],
            "screener_id": "cli-rev-a",
            "screener_kind": "human",
            "votes": [
                {"source_id": sid, "decision": "include"}
                if idx == 0
                else {
                    "source_id": sid,
                    "decision": "exclude",
                    "exclusion_reason": "wrong_intervention_phenomenon",
                }
                for idx, sid in enumerate(sids_batch)
            ],
        },
    )
    code_ra, env_ra = _run_cli_json(
        capsys,
        ["screen", "record", "--input", str(votes_a_file), "--workspace", str(ws.root), "--json"],
    )
    assert code_ra == int(ExitCode.OK), env_ra

    code_b, env_b = _run_cli_json(
        capsys,
        [
            "screen",
            "prepare",
            "--stage",
            "title_abstract",
            "--slot",
            "b",
            "--batch-size",
            "5",
            "--prioritize",
            "--ranker",
            "auto",
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert code_b == int(ExitCode.OK), env_b
    assert env_b["data"]["batch_id"] == env_a["data"]["batch_id"]
    assert env_b["data"]["source_ids"] == env_a["data"]["source_ids"]
    assert env_b["data"]["prioritization"]["scores"] == env_a["data"]["prioritization"]["scores"]

    # Record Slot B consensus votes (1 include followed by 4 consecutive excludes!)
    votes_b_file = tmp_path / "votes_b.json"
    write_json(
        votes_b_file,
        {
            "batch_id": env_b["data"]["batch_id"],
            "slot": "b",
            "batch_sha256": env_b["data"]["batch_sha256"],
            "screener_id": "cli-rev-b",
            "screener_kind": "human",
            "votes": [
                {"source_id": sid, "decision": "include"}
                if idx == 0
                else {
                    "source_id": sid,
                    "decision": "exclude",
                    "exclusion_reason": "wrong_intervention_phenomenon",
                }
                for idx, sid in enumerate(sids_batch)
            ],
        },
    )
    code_rb, env_rb = _run_cli_json(
        capsys,
        ["screen", "record", "--input", str(votes_b_file), "--workspace", str(ws.root), "--json"],
    )
    assert code_rb == int(ExitCode.OK), env_rb

    # 2. Next CLI prepare --prioritize switches to CNB trained on 1 include + 4 excludes
    code_a2, env_a2 = _run_cli_json(
        capsys,
        [
            "screen",
            "prepare",
            "--stage",
            "title_abstract",
            "--slot",
            "a",
            "--batch-size",
            "5",
            "--prioritize",
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert code_a2 == int(ExitCode.OK), env_a2
    assert env_a2["data"]["prioritization"]["effective_ranker"] == "cnb"
    assert env_a2["data"]["prioritization"]["training_counts"] == {
        "final_included": 1,
        "final_excluded": 4,
        "total_finalized": 5,
    }

    # 3. CLI `ri screen stats --json` exposes complete SAFE & hypergeometric stopping_telemetry
    code_st, env_st = _run_cli_json(
        capsys,
        [
            "screen",
            "stats",
            "--stage",
            "title_abstract",
            "--target-recall",
            "0.95",
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert code_st == int(ExitCode.OK), env_st
    st_ta = env_st["data"]["stages"]["title_abstract"]["stopping_telemetry"]
    assert st_ta == env_st["data"]["stopping_telemetry"]["title_abstract"]
    assert st_ta["advisory_only"] is True
    assert st_ta["never_auto_excludes"] is True
    assert st_ta["pool_size"] == 16
    assert st_ta["finalized_screened"] == 5
    assert st_ta["finalized_included"] == 1
    assert st_ta["finalized_excluded"] == 4
    assert st_ta["remaining_unscreened"] == 11
    assert st_ta["consecutive_irrelevant"] == 4
    # Exact check against hypergeom.cdf(0, M=11+4=15, K=1, n=4) = 11/15
    assert st_ta["hypergeometric"]["p_value"] == pytest.approx(11 / 15, abs=1e-7)
    assert st_ta["safe_criteria"]["min_screened_pct"]["met"] is True  # 5/16 = 31.25% >= 10%
    assert st_ta["safe_criteria"]["consecutive_irrelevant"]["met"] is False
    assert st_ta["safe_criteria"]["model_switched"]["met"] is False
    assert st_ta["safe_criteria"]["model_switched"]["recommended_ranker"] == "cnb"
    assert st_ta["status"] == "continue_screening"

    # 4. Invalid --target-recall fails cleanly with ExitCode.USAGE_ERROR
    code_bad, env_bad = _run_cli_json(
        capsys,
        [
            "screen",
            "stats",
            "--target-recall",
            "1.5",
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert code_bad == int(ExitCode.USAGE_ERROR)
    assert env_bad["errors"][0]["code"] == "INVALID_TARGET_RECALL"

    # Invalid ranker via Python API fails cleanly with INVALID_RANKER
    with pytest.raises(ScreeningError) as exc_info:
        prepare_screening(ws, stage="title_abstract", slot="a", prioritize=True, ranker="svm")
    assert exc_info.value.code == "INVALID_RANKER"

    # Direct stats call works with no stage filter (returns both stages)
    both = screening_stats(ws)
    assert "title_abstract" in both["stopping_telemetry"]
    assert "full_text" in both["stopping_telemetry"]
