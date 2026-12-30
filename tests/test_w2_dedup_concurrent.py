"""Wave 2 regression, concurrency, and benchmark suite for w2-disc-dedup.

Covers:
- R23-061: Clean-room MIT ASySD deduplication (6-key O(N log N) blocking, hard vetoes,
  3-zone policy, diameter-guarded Union-Find, monotonic survivorship, dedup_log.jsonl).
- R23-021: import_metadata() dedup + monotonic survivorship (never downgrades
  RETRACTED_BLOCKED or L1_FULLTEXT_SPAN or screened_out).
- R23-046: Concurrent 4-provider search_literature() & snowball() with deterministic parity,
  S2 pooled httpx.Client across chunks, and per-paper cache keys.
- R23-005: S2 fetched_utc TTL cache expiry.
- R23-002: YAML Billion Laughs alias-bomb rejection in import_metadata().
- R23-037: BibTeX/RIS import fidelity (LaTeX/Turkish accents, corporate author braces,
  unmatched quotes inside braces, @string macros, RIS JF > JO > T2 > PB precedence).
- R23-025: Thread-safe S2Pacer/OaiPacer, YÖK mkstemp + atomic_replace, locked catalog writes.
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from research_intel.core.io_utils import read_json, read_jsonl, write_json
from research_intel.core.workspace import Workspace
from research_intel.discovery import arxiv, semantic_scholar
from research_intel.discovery.dedup import (
    deduplicate_records,
    evaluate_pair,
    merge_source_records_monotonic,
    normalize_arxiv_base,
)
from research_intel.discovery.dergipark_oai import OaiPacer, _save_oai_records
from research_intel.discovery.http_client import AcademicHttpClient, ProviderRecord
from research_intel.discovery.orchestrator import (
    _parse_bibtex,
    _parse_ris,
    import_metadata,
    search_literature,
    snowball,
)
from research_intel.discovery.semantic_scholar import (
    S2_PAPER_BATCH_URL,
    S2_PAPER_SEARCH_URL,
    S2Pacer,
    _save_s2_records,
    fetch_papers_batch,
    search_papers,
)
from research_intel.discovery.yok_hitl import import_yok_thesis
from research_intel.schemas.catalog import (
    CslAuthor,
    CslIssued,
    CslItem,
    SourceFiles,
    SourceIdentifiers,
    SourceRecord,
    SourceVerification,
)
from research_intel.schemas.common import EvidenceTier, VerificationStatus


def _make_ws(tmp_path: Path, name: str = "w2-ws") -> Workspace:
    return Workspace.init_workspace(
        tmp_path / name,
        pack_id="literature-review",
        locale="tr",
        title="Wave 2 Dedup & Concurrency Test",
    )


def _make_source(
    source_id: str,
    citekey: str,
    title: str,
    *,
    doi: str | None = None,
    year: int | None = 2024,
    authors: list[CslAuthor] | None = None,
    tier: EvidenceTier = EvidenceTier.L2_ABSTRACT_ONLY,
    lifecycle: str = "verified",
    ver_status: VerificationStatus = VerificationStatus.VERIFIED,
    retraction_status: str = "clean",
    pdf_path: str | None = None,
    pdf_sha256: str | None = None,
    s2_paper_id: str | None = None,
    dergipark_oai_id: str | None = None,
) -> SourceRecord:
    return SourceRecord(
        source_id=source_id,
        citekey=citekey,
        csl=CslItem(
            id=citekey,
            type="article-journal",
            title=title,
            author=authors or [CslAuthor(family="Yılmaz", given="Ayşe")],
            issued=CslIssued(date_parts=[[year]]) if year else None,
            DOI=doi,
            abstract="Verified study abstract.",
        ),
        identifiers=SourceIdentifiers(
            doi=doi,
            s2_paper_id=s2_paper_id,
            dergipark_oai_id=dergipark_oai_id,
        ),
        evidence_tier=tier,
        lifecycle_status=lifecycle,  # type: ignore[arg-type]
        verification=SourceVerification(
            status=ver_status,
            retraction_status=retraction_status,  # type: ignore[arg-type]
            sources_consulted=["crossref"],
        ),
        files=SourceFiles(
            local_pdf_path=pdf_path,
            pdf_sha256=pdf_sha256,
            ingest_method="manual_hitl_upload" if pdf_path else "abstract_only",
        ),
    )


# ---------------------------------------------------------------------------
# 1. R23-061: ASySD 6-Key Blocking, Hard Vetoes, Diameter Guard & Scaling
# ---------------------------------------------------------------------------


def test_asysd_6_key_blocking_and_exact_id_bridges() -> None:
    assert normalize_arxiv_base("2409.13740v2") == "2409.13740"
    assert normalize_arxiv_base("https://arxiv.org/abs/2409.13740v1") == "2409.13740"
    assert normalize_arxiv_base("10.48550/arxiv.2409.13740") == "2409.13740"

    records = [
        # Pair 0+1: arXiv v1 + arXiv DOI 10.48550/arxiv.<base> bridge (Block 1 & 3)
        ProviderRecord(
            provider="arxiv",
            title="Scalable Evidence Synthesis for Clinical Trials",
            year=2024,
            authors=[CslAuthor(family="Kaya", given="Deniz")],
            arxiv_id="2409.13740v1",
            is_preprint=True,
            vor_status="preprint_only",
        ),
        ProviderRecord(
            provider="openalex",
            title="Scalable Evidence Synthesis for Clinical Trials",
            year=2024,
            authors=[CslAuthor(family="Kaya", given="Deniz")],
            doi="10.48550/arxiv.2409.13740",
            arxiv_id="2409.13740v2",
            is_preprint=True,
            vor_status="preprint_only",
        ),
        # Pair 2+3: Linked Preprint <-> VoR via vor_doi (Block 1 & 3)
        ProviderRecord(
            provider="arxiv",
            title="Transformer Triage Models in Emergency Care",
            year=2023,
            authors=[CslAuthor(family="Demir", given="Can")],
            doi="10.48550/arxiv.2305.00123",
            arxiv_id="2305.00123v1",
            vor_doi="10.1038/s41591-024-99999-1",
            is_preprint=True,
            vor_status="superseded_by_vor",
        ),
        ProviderRecord(
            provider="crossref",
            title="Transformer Triage Models in Emergency Care",
            year=2024,
            authors=[CslAuthor(family="Demir", given="Can")],
            doi="10.1038/s41591-024-99999-1",
            vor_status="vor",
            peer_reviewed=True,
        ),
        # Pair 4+5: Missing DOIs, Turkish diacritic folding + year +/-1 (Block 4)
        ProviderRecord(
            provider="dergipark_oai",
            title="Tıbbi Görüntülemede Öz-Dikkatli Derin Öğrenme Mimarileri",
            year=2023,
            authors=[CslAuthor(family="Yılmaz", given="Ayşe")],
            venue="Anadolu Tıp Dergisi",
        ),
        ProviderRecord(
            provider="openalex",
            title="Tibbi Goruntulemede Oz-Dikkatli Derin Ogrenme Mimarileri",
            year=2024,
            authors=[CslAuthor(family="Yilmaz", given="Ayse")],
            venue="Anadolu Tip Dergisi",
        ),
        # Pair 6+7: Bilingual TR<->EN dual titles caught by Block 5 (year, vol, start_page)
        ProviderRecord(
            provider="dergipark_oai",
            title="Klinik Karar Destek Sistemlerinde Güvenilirlik Analizi",
            year=2024,
            authors=[CslAuthor(family="Şahin", given="Mert")],
            venue="Anadolu Bilim Dergisi",
            volume="12",
            page="45-62",
            language="tr",
        ),
        ProviderRecord(
            provider="crossref",
            title="Reliability Analysis in Clinical Decision Support Systems",
            year=2024,
            authors=[CslAuthor(family="Sahin", given="Mert")],
            venue="Anatolian Journal of Science",
            volume="12",
            page="45-62",
            language="en",
        ),
        # Pair 8+9: Block 6 MinHash catching minor typo when author missing
        ProviderRecord(
            provider="europe_pmc",
            title="Comprehensive Evaluation of Multilevel Metaanalytic Heterogeneity Estimators",
            year=2025,
            authors=[CslAuthor(family="Ozturk", given="Selin")],
        ),
        ProviderRecord(
            provider="openalex",
            title="Comprehensive Evaluation of Multilevel Meta-Analytic Heterogeneity Estimators",
            year=2025,
            authors=[CslAuthor(family="Öztürk", given="Selin")],
        ),
    ]

    res = deduplicate_records(records)
    cluster_sets = [set(c.member_indices) for c in res.clusters]

    # Exact-ID & fuzzy pairs merged cleanly
    assert {0, 1} in cluster_sets
    assert {2, 3} in cluster_sets
    assert {4, 5} in cluster_sets
    assert {8, 9} in cluster_sets
    # Bilingual TR<->EN dual titles MUST land in gray_zone (neither dropped nor blindly merged!)
    assert {6} in cluster_sets
    assert {7} in cluster_sets
    bilingual_gz = [
        gz
        for gz in res.gray_zone_pairs
        if {gz.left_index, gz.right_index} == {6, 7}
    ]
    assert len(bilingual_gz) == 1
    assert bilingual_gz[0].match_rule == "bilingual_vol_page_gray_zone"


def test_asysd_hard_vetoes_and_editorial_asymmetry() -> None:
    # 1. Distinct valid DOIs NEVER merge even with identical title, authors & year
    r_doi1 = ProviderRecord(
        provider="crossref",
        title="Identical Systematic Review Title Across Two Distinct Publications",
        year=2024,
        authors=[CslAuthor(family="Smith", given="Alice")],
        doi="10.1000/distinct.one",
    )
    r_doi2 = ProviderRecord(
        provider="openalex",
        title="Identical Systematic Review Title Across Two Distinct Publications",
        year=2024,
        authors=[CslAuthor(family="Smith", given="Alice")],
        doi="10.1000/distinct.two",
    )
    ev_doi = evaluate_pair(r_doi1, r_doi2)
    assert ev_doi.decision == "distinct"
    assert ev_doi.veto_reason == "distinct_valid_dois"

    # 2. Distinct valid PMIDs NEVER merge
    r_pm1 = ProviderRecord(
        provider="europe_pmc",
        title="Clinical Biomarkers in Sepsis Diagnosis",
        year=2024,
        authors=[CslAuthor(family="Lee", given="Min")],
        pmid="39000001",
    )
    r_pm2 = ProviderRecord(
        provider="europe_pmc",
        title="Clinical Biomarkers in Sepsis Diagnosis",
        year=2024,
        authors=[CslAuthor(family="Lee", given="Min")],
        pmid="39000002",
    )
    ev_pmid = evaluate_pair(r_pm1, r_pm2)
    assert ev_pmid.decision == "distinct"
    assert ev_pmid.veto_reason == "distinct_valid_pmids"

    # 3. Generic editorial titles ("Editorial", "Corrigendum", "Erratum") vetoed without
    # matching author + volume + start_page, and allowed when all match
    ed_a = ProviderRecord(
        provider="crossref",
        title="Editorial",
        year=2024,
        authors=[CslAuthor(family="Brown", given="K.")],
        volume="10",
        page="1-2",
    )
    ed_b = ProviderRecord(
        provider="openalex",
        title="Editorial",
        year=2024,
        authors=[CslAuthor(family="Green", given="M.")],
        volume="11",
        page="1-2",
    )
    ev_ed_diff = evaluate_pair(ed_a, ed_b)
    assert ev_ed_diff.decision == "distinct"
    assert ev_ed_diff.veto_reason == "generic_editorial_without_biblio_match"

    ed_same = ProviderRecord(
        provider="openalex",
        title="Editorial",
        year=2024,
        authors=[CslAuthor(family="Brown", given="K.")],
        volume="10",
        page="1-2",
    )
    ev_ed_same = evaluate_pair(ed_a, ed_same)
    assert ev_ed_same.decision == "auto_merge"

    # 4. Editorial / notice asymmetry: original paper vs "Comment on ..." or "Erratum ..."
    orig = ProviderRecord(
        provider="crossref",
        title="Deep Learning for Automated Chest Radiography",
        year=2024,
        authors=[CslAuthor(family="Patel", given="Raj")],
    )
    comment = ProviderRecord(
        provider="openalex",
        title="Comment on Deep Learning for Automated Chest Radiography",
        year=2024,
        authors=[CslAuthor(family="Patel", given="Raj")],
    )
    ev_asym = evaluate_pair(orig, comment)
    assert ev_asym.decision == "distinct"
    assert ev_asym.veto_reason == "editorial_notice_asymmetry"

    # 5. Distinct series parts (Part I vs Part II)
    p1 = ProviderRecord(
        provider="crossref",
        title="Acoustic Phonetics of Anatolian Dialects Part I",
        year=2024,
        authors=[CslAuthor(family="Acar", given="Ece")],
    )
    p2 = ProviderRecord(
        provider="crossref",
        title="Acoustic Phonetics of Anatolian Dialects Part II",
        year=2024,
        authors=[CslAuthor(family="Acar", given="Ece")],
    )
    ev_parts = evaluate_pair(p1, p2)
    assert ev_parts.decision == "distinct"
    assert ev_parts.veto_reason == "distinct_series_parts"


def test_asysd_diameter_guard_blocks_transitive_doi_and_chain_collapse() -> None:
    # Transitive DOI bridge: A(DOI-1) ~ M(no DOI) ~ B(DOI-2) MUST NEVER merge A and B!
    a = ProviderRecord(
        provider="crossref",
        title="Robust Bayesian Hierarchical Modeling for Longitudinal Cohorts",
        year=2024,
        authors=[CslAuthor(family="Chen", given="Wei")],
        doi="10.1000/chain.doi.1",
    )
    m = ProviderRecord(
        provider="openalex",
        title="Robust Bayesian Hierarchical Modeling for Longitudinal Cohorts",
        year=2024,
        authors=[CslAuthor(family="Chen", given="Wei")],
        doi=None,
    )
    b = ProviderRecord(
        provider="europe_pmc",
        title="Robust Bayesian Hierarchical Modeling for Longitudinal Cohorts",
        year=2024,
        authors=[CslAuthor(family="Chen", given="Wei")],
        doi="10.1000/chain.doi.2",
    )
    res = deduplicate_records([a, m, b])
    assert len(res.clusters) == 2
    for clu in res.clusters:
        dois = {[a, m, b][idx].doi for idx in clu.member_indices if [a, m, b][idx].doi}
        assert len(dois) <= 1
    assert any(gz.match_rule == "diameter_guard_blocked" for gz in res.gray_zone_pairs)

    # Transitive title-drift chain: consecutive steps high, endpoints below diameter floor
    chain = [
        ProviderRecord(
            provider="openalex",
            title="Alpha Beta Gamma Delta Epsilon Zeta Eta Theta Iota Kappa Lambda",
            year=2024,
            authors=[CslAuthor(family="Yilmaz", given="Ali")],
        ),
        ProviderRecord(
            provider="crossref",
            title="Alpha Beta Gamma Delta Epsilon Zeta Eta Theta Iota Mu Nu",
            year=2024,
            authors=[CslAuthor(family="Yilmaz", given="Ali")],
        ),
        ProviderRecord(
            provider="europe_pmc",
            title="Alpha Beta Gamma Delta Epsilon Zeta Eta Xi Omicron Mu Nu",
            year=2024,
            authors=[CslAuthor(family="Yilmaz", given="Ali")],
        ),
        ProviderRecord(
            provider="arxiv",
            title="Sigma Tau Upsilon Phi Chi Psi Omega Xi Omicron Mu Nu",
            year=2024,
            authors=[CslAuthor(family="Yilmaz", given="Ali")],
        ),
    ]
    res_chain = deduplicate_records(chain, auto_merge_threshold=0.78, diameter_threshold=0.70)
    # Endpoints 0 and 3 share very few tokens (<0.70) -> MUST NOT end up in same cluster!
    for clu in res_chain.clusters:
        assert not ({0, 3}.issubset(set(clu.member_indices)))


def test_asysd_dedup_o_n_log_n_scaling_1500_records() -> None:
    recs: list[ProviderRecord] = []
    # 900 unique records + 450 DOI duplicates + 150 fuzzy duplicates = 1500 total -> 900 unique!
    for i in range(900):
        year = 2016 + (i % 10)
        recs.append(
            ProviderRecord(
                provider="openalex",
                title=f"Quantitative Biomarker Assessment Protocol Number {i:04d} Cohort Study",
                year=year,
                authors=[CslAuthor(family=f"Researcher{i:04d}", given="Alex")],
                doi=f"10.1000/scale.{i:04d}" if i < 750 else None,
            )
        )
    for i in range(450):
        year = 2016 + (i % 10)
        recs.append(
            ProviderRecord(
                provider="crossref",
                title=f"Quantitative Biomarker Assessment Protocol Number {i:04d} Cohort Study",
                year=year,
                authors=[CslAuthor(family=f"Researcher{i:04d}", given="Alex")],
                doi=f"10.1000/scale.{i:04d}",
            )
        )
    for i in range(750, 900):
        year = 2016 + (i % 10)
        recs.append(
            ProviderRecord(
                provider="europe_pmc",
                title=f"Quantitative Biomarker Assessment Protocol Number {i:04d} Cohort Study.",
                year=year,
                authors=[CslAuthor(family=f"Researcher{i:04d}", given="A.")],
                doi=None,
            )
        )

    t0 = time.perf_counter()
    res = deduplicate_records(recs)
    elapsed = time.perf_counter() - t0

    assert len(res.clusters) == 900
    assert res.duplicates_merged == 600
    assert elapsed < 2.0  # O(N log N) runs far faster than O(N^2)


# ---------------------------------------------------------------------------
# 2. R23-021 & R23-002: import_metadata Monotonic Survivorship & YAML Bomb Guard
# ---------------------------------------------------------------------------


def test_r23_021_import_metadata_preserves_retracted_l1_and_screened_out(tmp_path: Path) -> None:
    ws = _make_ws(tmp_path, "r23-021-import")
    retracted = _make_source(
        "src-retracted-001",
        "Retracted2022",
        "Fabricated Drug Efficacy Trial",
        doi="10.1000/retracted.001",
        year=2022,
        tier=EvidenceTier.RETRACTED_BLOCKED,
        lifecycle="blocked_retracted",
        ver_status=VerificationStatus.RETRACTED_BLOCKED,
        retraction_status="retracted",
    )
    l1_fulltext = _make_source(
        "src-fulltext-002",
        "Fulltext2024",
        "Verified Full Text Clinical Evaluation",
        doi="10.1000/fulltext.002",
        year=2024,
        tier=EvidenceTier.L1_FULLTEXT_SPAN,
        lifecycle="full_text_parsed",
        ver_status=VerificationStatus.VERIFIED,
        retraction_status="clean",
        pdf_path="sources/pdfs/p2.pdf",
        pdf_sha256="a" * 64,
    )
    screened_out = _make_source(
        "src-screenout-003",
        "ScreenedOut2023",
        "Excluded Off Topic Study",
        doi="10.1000/screenout.003",
        year=2023,
        tier=EvidenceTier.L2_ABSTRACT_ONLY,
        lifecycle="screened_out",
        ver_status=VerificationStatus.VERIFIED,
        retraction_status="clean",
    )
    with ws.update_catalog() as cat:
        for s in (retracted, l1_fulltext, screened_out):
            cat.upsert(s)

    bib_payload = """
@article{RetractedDup,
  title = {Fabricated Drug Efficacy Trial},
  author = {Yılmaz, Ayşe},
  year = {2022},
  doi = {10.1000/retracted.001}
}
@article{FulltextDup,
  title = {Verified Full Text Clinical Evaluation},
  author = {Yılmaz, Ayşe},
  year = {2024},
  volume = {18},
  doi = {10.1000/fulltext.002}
}
@article{ScreenedOutDup,
  title = {Excluded Off Topic Study},
  author = {Yılmaz, Ayşe},
  year = {2023},
  doi = {10.1000/screenout.003}
}
@article{FreshPaperA,
  title = {Brand New Multi-Center Randomized Trial},
  author = {Kaya, Ali},
  year = {2025},
  doi = {10.1000/brandnew.004}
}
@article{FreshPaperADup,
  title = {Brand New Multi-Center Randomized Trial},
  author = {Kaya, Ali},
  year = {2025},
  doi = {10.1000/brandnew.004},
  pages = {100-115}
}
"""
    res = import_metadata(ws, raw_text=bib_payload, fmt="bibtex", save=True)
    assert res.detected_format == "bibtex"
    assert res.merged_count == 4  # 1 within-batch + 3 against catalog
    assert any(w.code == "IMPORT_PRESERVED_RETRACTED" for w in res.warnings)
    assert any(w.code == "IMPORT_PRESERVED_L1_FULLTEXT" for w in res.warnings)

    cat_after = ws.load_catalog()
    assert len(cat_after.sources) == 4  # 3 existing preserved + 1 unique new

    rec_ret = cat_after.get_by_id("src-retracted-001")
    assert rec_ret is not None
    assert rec_ret.evidence_tier == EvidenceTier.RETRACTED_BLOCKED
    assert rec_ret.lifecycle_status == "blocked_retracted"
    assert rec_ret.verification.retraction_status == "retracted"
    assert rec_ret.verification.status == VerificationStatus.RETRACTED_BLOCKED

    rec_l1 = cat_after.get_by_id("src-fulltext-002")
    assert rec_l1 is not None
    assert rec_l1.evidence_tier == EvidenceTier.L1_FULLTEXT_SPAN
    assert rec_l1.lifecycle_status == "full_text_parsed"
    assert rec_l1.files.pdf_sha256 == "a" * 64
    assert rec_l1.csl.volume == "18"  # Monotonically enriched missing field!

    rec_so = cat_after.get_by_id("src-screenout-003")
    assert rec_so is not None
    assert rec_so.lifecycle_status == "screened_out"

    # Audited dedup_log.jsonl written cleanly with schema_version 2.0.0
    dedup_log = read_jsonl(ws.sources_dir / "dedup_log.jsonl")
    assert len(dedup_log) == 4
    assert all(entry["schema_version"] == "2.0.0" for entry in dedup_log)
    assert all(entry["operation"] == "import" for entry in dedup_log)


def test_r23_002_import_metadata_rejects_yaml_billion_laughs_bomb(tmp_path: Path) -> None:
    ws = _make_ws(tmp_path, "r23-002-yaml-bomb")
    yaml_bomb = "\n".join(
        [
            "a: &a [x, x, x, x, x, x, x, x, x, x]",
            "b: &b [*a, *a, *a, *a, *a, *a, *a, *a, *a, *a]",
            "c: &c [*b, *b, *b, *b, *b, *b, *b, *b, *b, *b]",
            "d: &d [*c, *c, *c, *c, *c, *c, *c, *c, *c, *c]",
            "e: &e [*d, *d, *d, *d, *d, *d, *d, *d, *d, *d]",
            "f: &f [*e, *e, *e, *e, *e, *e, *e, *e, *e, *e]",
        ]
    )
    t0 = time.perf_counter()
    with pytest.raises(ValueError, match="aliases/anchors are disallowed"):
        import_metadata(ws, raw_text=yaml_bomb, fmt="json", save=False)
    assert time.perf_counter() - t0 < 1.0


# ---------------------------------------------------------------------------
# 3. R23-037: BibTeX & RIS Import Fidelity
# ---------------------------------------------------------------------------


def test_r23_037_bibtex_and_ris_import_fidelity() -> None:
    bib = (
        r"@string{jname = {Anadolu Bilim Dergisi}}"
        "\n\n"
        r"@article{tr_accents_2025,"
        "\n"
        r'  title = {G\"okhan \"Ozdemir \& Ren\'e: {\c{c}}al{\i}{\c{s}}ma '
        r'100\% sa{\u{g}}l{\i}k g{\"u}veni {\.{I}}stanbul {\textbraceleft}x{\textbraceright}},'
        "\n"
        r"  author = {{TÜBİTAK} and {World Health Organization and UNICEF} "
        r"and Y{\i}lmaz, Ay{\c{s}}e},"
        "\n"
        r"  journal = jname # { (Special Issue)},"
        "\n"
        r"  year = {2025},"
        "\n"
        r"  language = {tr}"
        "\n}\n\n"
        r"@techreport{wafer_quote_2024,"
        "\n"
        r'  title = {12" Wafer Fabrication in Cleanrooms},'
        "\n"
        r"  author = {{IEEE Standards Association}},"
        "\n"
        r"  institution = {Institute of Electrical and Electronics Engineers},"
        "\n"
        r"  year = {2024}"
        "\n}\n\n"
        r"@article{after_unmatched_quote,"
        "\n"
        r"  title = {Entry Immediately Following Unmatched Quote Inside Braces},"
        "\n"
        r"  author = {Demir, Can},"
        "\n"
        r"  year = {2025}"
        "\n}\n"
    )
    parsed_bib = _parse_bibtex(bib)
    assert len(parsed_bib) == 3

    e0 = parsed_bib[0]
    assert e0["title"] == "Gökhan Özdemir & René: çalışma 100% sağlık güveni İstanbul {x}"
    assert e0["venue"] == "Anadolu Bilim Dergisi (Special Issue)"
    assert e0["language"] == "tr"
    assert len(e0["authors"]) == 3
    assert e0["authors"][0].literal == "TÜBİTAK"
    assert e0["authors"][1].literal == "World Health Organization and UNICEF"
    assert e0["authors"][2].family == "Yılmaz"
    assert e0["authors"][2].given == "Ayşe"

    e1 = parsed_bib[1]
    assert e1["title"] == '12" Wafer Fabrication in Cleanrooms'
    assert e1["venue"] == "Institute of Electrical and Electronics Engineers"
    assert e1["authors"][0].literal == "IEEE Standards Association"

    # Third entry MUST NOT be swallowed by 12" inside braces of entry 2!
    e2 = parsed_bib[2]
    assert e2["citekey"] == "after_unmatched_quote"
    assert e2["year"] == 2025

    # RIS venue precedence: JF > JO > T2 > PB even when PB comes first!
    ris = (
        "TY  - JOUR\n"
        "ID  - Kaya2025Ris\n"
        "TI  - RIS Precedence Verification Study\n"
        "PB  - Springer Nature Publisher\n"
        "T2  - Secondary Book Title\n"
        "JO  - Nat. Mach. Intell.\n"
        "JF  - Nature Machine Intelligence\n"
        "A2  - Editor, Secondary\n"
        "DA  - 2025/04/10\n"
        "LA  - en\n"
        "VL  - 7\n"
        "SP  - 101\n"
        "EP  - 118\n"
        "ER  -\n"
    )
    parsed_ris = _parse_ris(ris)
    assert len(parsed_ris) == 1
    r0 = parsed_ris[0]
    assert r0["venue"] == "Nature Machine Intelligence"
    assert r0["year"] == 2025
    assert r0["language"] == "en"
    assert r0["citekey"] == "Kaya2025Ris"
    assert r0["authors"][0].family == "Editor"


# ---------------------------------------------------------------------------
# 4. R23-046: Concurrent 4-Provider Discovery & Snowball Speedup + Parity
# ---------------------------------------------------------------------------


def test_r23_046_concurrent_4_provider_search_speedup_and_deterministic_parity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws_serial = _make_ws(tmp_path, "ws-serial")
    ws_parallel = _make_ws(tmp_path, "ws-parallel")
    monkeypatch.setenv("OPENALEX_API_KEY", "test-oa-key-w2-concurrent-999")
    monkeypatch.setattr(arxiv, "_DEFAULT_PACER", arxiv.ArxivPacer(0.0, sleep_fn=lambda _: None))

    delays = {
        "api.openalex.org": 0.24,
        "api.crossref.org": 0.20,
        "www.ebi.ac.uk": 0.18,
        "export.arxiv.org": 0.26,
    }
    shared_doi = "10.1000/w2.shared.hit"

    def _mock_handler(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        time.sleep(delays.get(host, 0.0))
        if host == "api.openalex.org":
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "id": "https://openalex.org/W2300000001",
                            "doi": f"https://doi.org/{shared_doi}",
                            "title": "Shared Concurrent Synthesis Benchmark",
                            "publication_year": 2025,
                            "authorships": [{"author": {"display_name": "Alice Smith"}}],
                        },
                        {
                            "id": "https://openalex.org/W2300000002",
                            "doi": "https://doi.org/10.1000/oa.only.2",
                            "title": "OpenAlex Unique Paper Two",
                            "publication_year": 2025,
                            "authorships": [{"author": {"display_name": "Bob Jones"}}],
                        },
                    ]
                },
            )
        if host == "api.crossref.org":
            return httpx.Response(
                200,
                json={
                    "message": {
                        "items": [
                            {
                                "DOI": shared_doi,
                                "title": ["Shared Concurrent Synthesis Benchmark"],
                                "author": [{"family": "Smith", "given": "Alice"}],
                                "issued": {"date-parts": [[2025]]},
                                "type": "journal-article",
                            },
                            {
                                "DOI": "10.1000/cr.only.2",
                                "title": "Crossref Unique Paper Two",
                                "author": [{"family": "Kaya", "given": "Ali"}],
                                "issued": {"date-parts": [[2025]]},
                                "type": "journal-article",
                            },
                        ]
                    }
                },
            )
        if host == "www.ebi.ac.uk":
            return httpx.Response(
                200,
                json={
                    "resultList": {
                        "result": [
                            {
                                "id": "38000001",
                                "source": "MED",
                                "pmid": "38000001",
                                "doi": "10.1000/epmc.only.1",
                                "title": "Europe PMC Unique Paper One",
                                "pubYear": "2025",
                                "abstractText": "Clinical abstract text.",
                                "authorList": {
                                    "author": [{"lastName": "Yilmaz", "firstName": "Ayse"}]
                                },
                            }
                        ]
                    }
                },
            )
        if host == "export.arxiv.org":
            xml = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <entry>
    <id>http://arxiv.org/abs/2501.12345v1</id>
    <published>2025-01-10T00:00:00Z</published>
    <title>ArXiv Unique Preprint One</title>
    <summary>Preprint abstract.</summary>
    <author><name>Can Demir</name></author>
  </entry>
</feed>"""
            return httpx.Response(200, text=xml)
        return httpx.Response(404)

    transport = httpx.MockTransport(_mock_handler)
    with AcademicHttpClient(
        cache_dir=None,
        use_cache=False,
        client=httpx.Client(transport=transport),
        sleep_fn=lambda _: None,
    ) as client_serial:
        t0 = time.perf_counter()
        res_serial = search_literature(
            ws_serial,
            "concurrent synthesis",
            providers=["openalex", "crossref", "europe_pmc", "arxiv"],
            limit=10,
            save=True,
            http=client_serial,
            max_workers=1,
        )
        t_serial = time.perf_counter() - t0

    with AcademicHttpClient(
        cache_dir=None,
        use_cache=False,
        client=httpx.Client(transport=transport),
        sleep_fn=lambda _: None,
    ) as client_parallel:
        t1 = time.perf_counter()
        res_parallel = search_literature(
            ws_parallel,
            "concurrent synthesis",
            providers=["openalex", "crossref", "europe_pmc", "arxiv"],
            limit=10,
            save=True,
            http=client_parallel,
            max_workers=4,
        )
        t_parallel = time.perf_counter() - t1

    # Significant wall-clock speedup (~3x locally; < 0.80x CI-safe on 2-core runners)
    assert t_serial >= 0.80
    assert t_parallel < t_serial * 0.80

    # Exact deterministic parity in order, IDs, citekeys, and provider provenance!
    assert res_parallel.providers_queried == res_serial.providers_queried
    assert res_parallel.providers_succeeded == res_serial.providers_succeeded
    assert [c.source_id for c in res_parallel.candidates] == [
        c.source_id for c in res_serial.candidates
    ]
    assert [c.citekey for c in res_parallel.candidates] == [
        c.citekey for c in res_serial.candidates
    ]
    assert [c.verification.sources_consulted for c in res_parallel.candidates] == [
        c.verification.sources_consulted for c in res_serial.candidates
    ]
    # Audited dedup_log.jsonl recorded the shared DOI merge
    dedup_rows = read_jsonl(ws_parallel.sources_dir / "dedup_log.jsonl")
    assert len(dedup_rows) >= 1
    assert dedup_rows[0]["match_rule"] == "exact_doi"


def test_r23_046_concurrent_snowball_both_directions_speedup_and_parity(tmp_path: Path) -> None:
    ws_s = _make_ws(tmp_path, "snow-serial")
    ws_p = _make_ws(tmp_path, "snow-parallel")
    seed = _make_source(
        "src-seed-2020",
        "Seed2020",
        "Seed Citation Graph Paper",
        doi="10.1000/seed.2020",
        year=2020,
    )
    seed.identifiers.openalex_id = "W2000000001"
    for w in (ws_s, ws_p):
        with w.update_catalog() as cat:
            cat.upsert(seed.model_copy(deep=True))

    def _snow_handler(request: httpx.Request) -> httpx.Response:
        url_str = str(request.url)
        if "/works/W2000000001" in url_str:
            return httpx.Response(
                200,
                json={
                    "id": "https://openalex.org/W2000000001",
                    "doi": "https://doi.org/10.1000/seed.2020",
                    "title": "Seed Citation Graph Paper",
                    "publication_year": 2020,
                    "referenced_works": ["https://openalex.org/W1000000002"],
                },
            )
        if "cites:W2000000001" in request.url.params.get("filter", ""):
            time.sleep(0.22)
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "id": "https://openalex.org/W3000000003",
                            "doi": "https://doi.org/10.1000/citing.2024",
                            "title": "Forward Citing Study",
                            "publication_year": 2024,
                            "authorships": [{"author": {"display_name": "Forward Author"}}],
                        }
                    ]
                },
            )
        if "api.openalex.org/works" in url_str:
            time.sleep(0.11)
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "id": "https://openalex.org/W1000000002",
                            "doi": "https://doi.org/10.1000/ref.2018",
                            "title": "Backward Reference Study",
                            "publication_year": 2018,
                            "authorships": [{"author": {"display_name": "Back Author"}}],
                        }
                    ]
                },
            )
        if "api.crossref.org/works/" in url_str:
            time.sleep(0.11)
            return httpx.Response(
                200,
                json={
                    "message": {
                        "DOI": "10.1000/seed.2020",
                        "title": ["Seed Citation Graph Paper"],
                        "reference": [
                            {
                                "DOI": "10.1000/ref.2018",
                                "article-title": "Backward Reference Study",
                                "author": "Back Author",
                                "year": "2018",
                            }
                        ],
                    }
                },
            )
        return httpx.Response(404)

    transport = httpx.MockTransport(_snow_handler)
    with AcademicHttpClient(
        cache_dir=None, use_cache=False, client=httpx.Client(transport=transport)
    ) as c1:
        t0 = time.perf_counter()
        rs = snowball(
            ws_s,
            "src-seed-2020",
            direction="both",
            limit=10,
            save=True,
            http=c1,
            max_workers=1,
        )
        ts = time.perf_counter() - t0

    with AcademicHttpClient(
        cache_dir=None, use_cache=False, client=httpx.Client(transport=transport)
    ) as c2:
        t1 = time.perf_counter()
        rp = snowball(
            ws_p,
            "src-seed-2020",
            direction="both",
            limit=10,
            save=True,
            http=c2,
            max_workers=4,
        )
        tp = time.perf_counter() - t1

    assert ts >= 0.40
    assert tp < ts * 0.85
    assert [c.source_id for c in rp.candidates] == [c.source_id for c in rs.candidates]


# ---------------------------------------------------------------------------
# 5. R23-005 & R23-046: S2 Pooled httpx.Client, Per-Paper Cache & TTL Expiry
# ---------------------------------------------------------------------------


def test_r23_005_r23_046_s2_pooled_client_per_paper_cache_and_ttl_expiry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = _make_ws(tmp_path, "s2-pool-ttl")
    created_clients: list[httpx.Client] = []
    real_make_client = semantic_scholar._make_pooled_s2_client

    def _spy_make_client(**kwargs: Any) -> httpx.Client:
        cli = real_make_client(**kwargs)
        created_clients.append(cli)
        return cli

    monkeypatch.setattr(semantic_scholar, "_make_pooled_s2_client", _spy_make_client)

    def _make_item(num: int, title_suffix: str = "v1") -> dict[str, Any]:
        return {
            "paperId": f"{num:040x}",
            "externalIds": {"DOI": f"10.1000/s2pool.{num}"},
            "title": f"Pooled S2 Paper {num} ({title_suffix})",
            "abstract": f"Abstract {num}.",
            "year": 2024,
            "authors": [{"name": f"Author {num}"}],
        }

    version_tag = {"v": "v1"}
    requested_batches: list[list[str]] = []

    def _s2_batch_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        ids_req: list[str] = body["ids"]
        requested_batches.append(list(ids_req))
        return httpx.Response(
            200,
            json=[_make_item(int(pid.rsplit(".", 1)[-1]), version_tag["v"]) for pid in ids_req],
        )

    pacer = S2Pacer(min_interval_sec=1.0, clock=lambda: 100.0, sleep_fn=lambda _: None)

    with respx.mock(assert_all_mocked=True) as mock:
        route = mock.post(S2_PAPER_BATCH_URL).mock(side_effect=_s2_batch_handler)

        # 5 IDs with chunk_size=2 -> 3 HTTP chunks, MUST create ONLY 1 pooled httpx.Client!
        r1 = fetch_papers_batch(
            [f"10.1000/s2pool.{i}" for i in range(1, 6)],
            chunk_size=2,
            ws=ws,
            pacer=pacer,
        )
        assert r1.ok and r1.chunks_sent == 3 and r1.resolved_count == 5
        assert len(created_clients) == 1
        assert route.call_count == 3

        # Reordered subset [5, 2, 1] -> 100% per-paper cache hit, 0 HTTP calls!
        r2 = fetch_papers_batch(
            ["10.1000/s2pool.5", "10.1000/s2pool.2", "10.1000/s2pool.1"],
            chunk_size=2,
            ws=ws,
            pacer=pacer,
        )
        assert r2.ok and r2.chunks_sent == 0 and r2.cache_hits == 3
        assert route.call_count == 3
        assert [r.identifiers.doi for r in r2.records] == [
            "10.1000/s2pool.5",
            "10.1000/s2pool.2",
            "10.1000/s2pool.1",
        ]

        # Partial overlap [2, 6]: paper 2 from cache, ONLY paper 6 fetched over HTTP!
        r3 = fetch_papers_batch(
            ["10.1000/s2pool.2", "10.1000/s2pool.6"],
            chunk_size=2,
            ws=ws,
            pacer=pacer,
        )
        assert r3.ok and r3.chunks_sent == 1 and r3.cache_hits == 1
        assert requested_batches[-1] == ["DOI:10.1000/s2pool.6"]

        # Backdate paper 1's fetched_utc in per-paper store -> expired entry re-fetched!
        store_files = list(ws.cache_dir.glob("*.json"))
        assert len(store_files) == 1
        store_data = read_json(store_files[0])
        canon_fields = semantic_scholar._canonical_fields(semantic_scholar.S2_DEFAULT_FIELDS)
        key_p1 = semantic_scholar._paper_cache_key(canon_fields, "DOI:10.1000/s2pool.1")
        expired_iso = (datetime.now(UTC) - timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
        store_data["entries"][key_p1]["fetched_utc"] = expired_iso
        write_json(store_files[0], store_data)

        version_tag["v"] = "v2-refreshed"
        r4 = fetch_papers_batch(
            ["10.1000/s2pool.1", "10.1000/s2pool.2"],
            ws=ws,
            pacer=pacer,
        )
        assert r4.ok and r4.cache_hits == 1 and r4.chunks_sent == 1
        assert requested_batches[-1] == ["DOI:10.1000/s2pool.1"]
        assert "v2-refreshed" in r4.records[0].csl.title
        assert "(v1)" in r4.records[1].csl.title

    # Also verify TTL expiry on search_papers()
    with respx.mock(assert_all_mocked=True) as mock:
        search_route = mock.get(S2_PAPER_SEARCH_URL).mock(
            return_value=httpx.Response(200, json={"total": 1, "data": [_make_item(99, "fresh")]})
        )
        s1 = search_papers("ttl check query", ws=ws, pacer=pacer)
        assert s1.ok and not s1.from_cache and search_route.call_count == 1
        s2 = search_papers("ttl check query", ws=ws, pacer=pacer)
        assert s2.ok and s2.from_cache and search_route.call_count == 1
        # Zero TTL forces fresh refetch!
        s3 = search_papers("ttl check query", ws=ws, pacer=pacer, cache_ttl_seconds=0.0)
        assert s3.ok and not s3.from_cache and search_route.call_count == 2


# ---------------------------------------------------------------------------
# 6. R23-025: Thread-Safe Pacers, YÖK mkstemp & Concurrent Catalog Locking
# ---------------------------------------------------------------------------


def test_r23_025_pacer_thread_safety_yok_mkstemp_and_concurrent_catalog_writes(
    tmp_path: Path,
) -> None:
    # 1. S2Pacer & OaiPacer mutual exclusion under concurrent threads
    def _assert_pacer_thread_safe(pacer_cls: Any, interval: float) -> None:
        state_lock = threading.Lock()
        virtual_now = [0.0]
        active_inside = [0]
        overlap_detected = [False]
        timestamps: list[float] = []

        def _clock() -> float:
            with state_lock:
                return virtual_now[0]

        def _sleep(sec: float) -> None:
            with state_lock:
                virtual_now[0] += sec

        pacer = pacer_cls(min_interval_sec=interval, clock=_clock, sleep_fn=_sleep)

        def _worker() -> None:
            with pacer.request_slot():
                with state_lock:
                    active_inside[0] += 1
                    if active_inside[0] > 1:
                        overlap_detected[0] = True
                    timestamps.append(virtual_now[0])
                time.sleep(0.005)
                with state_lock:
                    active_inside[0] -= 1

        with ThreadPoolExecutor(max_workers=6) as pool:
            futs = [pool.submit(_worker) for _ in range(12)]
            for f in futs:
                f.result()

        assert overlap_detected[0] is False
        assert len(timestamps) == 12
        for prev, nxt in zip(timestamps, timestamps[1:], strict=False):
            assert nxt - prev >= interval - 1e-6

    _assert_pacer_thread_safe(S2Pacer, 1.0)
    _assert_pacer_thread_safe(OaiPacer, 1.5)

    # 2. YÖK external PDF import uses mkstemp + atomic_replace safely under concurrency
    ws = _make_ws(tmp_path, "yok-concurrent-ws")
    ext_pdf = tmp_path / "external_thesis.pdf"
    pdf_bytes = b"%PDF-1.4\n% Concurrent YOK thesis test fixture\n%%EOF\n"
    ext_pdf.write_bytes(pdf_bytes)
    expected_sha = hashlib.sha256(pdf_bytes).hexdigest()

    def _yok_worker(i: int) -> str:
        res = import_yok_thesis(
            ws,
            thesis_no=f"71000{i}",
            title=f"Eşzamanlı YÖK Tezi {i}",
            author=f"Yazar{i}, Ali",
            year=2025,
            university="ODTÜ",
            pdf_path=ext_pdf,
            save=True,
        )
        assert res.pdf_verified is True
        assert res.pdf_sha256 == expected_sha
        return res.record.source_id

    with ThreadPoolExecutor(max_workers=4) as pool:
        yok_ids = [f.result() for f in [pool.submit(_yok_worker, i) for i in range(6)]]

    assert len(set(yok_ids)) == 6
    # Zero leftover .tmp files in sources/pdfs/
    leftover_tmps = list(ws.pdfs_dir.glob("*.tmp"))
    assert leftover_tmps == []

    # Re-importing metadata-only (L3) for existing L1 YÖK thesis MUST NOT downgrade it!
    res_meta_only = import_yok_thesis(
        ws,
        thesis_no="710000",
        title="Eşzamanlı YÖK Tezi 0",
        author="Yazar0, Ali",
        year=2025,
        university="ODTÜ",
        pdf_path=None,
        save=True,
    )
    assert res_meta_only.record.evidence_tier == EvidenceTier.L1_FULLTEXT_SPAN
    assert res_meta_only.record.files.pdf_sha256 == expected_sha

    # 3. Concurrent locked catalog writes across OAI + S2 + YÖK lose ZERO updates!
    def _oai_save_worker(i: int) -> None:
        rec = _make_source(
            f"src-oai-conc-{i:02d}",
            f"OaiConc2025_{i:02d}",
            f"Concurrent OAI Record {i}",
            doi=f"10.5555/oai.conc.{i:02d}",
            dergipark_oai_id=f"oai:dergipark.org.tr:j/{i}",
        )
        _save_oai_records(ws, [rec])

    def _s2_save_worker(i: int) -> None:
        rec = _make_source(
            f"src-s2-conc-{i:02d}",
            f"S2Conc2025_{i:02d}",
            f"Concurrent S2 Record {i}",
            doi=f"10.5555/s2.conc.{i:02d}",
            s2_paper_id=f"{i + 100:040x}",
        )
        _save_s2_records(ws, [rec])

    with ThreadPoolExecutor(max_workers=6) as pool:
        futs = [pool.submit(_oai_save_worker, i) for i in range(6)] + [
            pool.submit(_s2_save_worker, i) for i in range(6)
        ]
        for f in futs:
            f.result()

    final_cat = ws.load_catalog()
    # 6 YÖK + 6 OAI + 6 S2 = 18 sources, ZERO lost updates!
    assert len(final_cat.sources) == 18


def test_merge_source_records_monotonic_direct_unit_invariants() -> None:
    retracted = _make_source(
        "src-ret-unit",
        "RetUnit2023",
        "Unit Retracted Study",
        doi="10.1000/ret.unit",
        tier=EvidenceTier.RETRACTED_BLOCKED,
        lifecycle="blocked_retracted",
        ver_status=VerificationStatus.RETRACTED_BLOCKED,
        retraction_status="retracted",
    )
    incoming_l3 = _make_source(
        "src-inc-l3",
        "IncL32023",
        "Unit Retracted Study",
        doi="10.1000/ret.unit",
        tier=EvidenceTier.L3_METADATA_CITED,
        lifecycle="verified",
        ver_status=VerificationStatus.MANUAL_HITL_VERIFIED,
        retraction_status="unchecked",
    )
    merged = merge_source_records_monotonic(retracted, incoming_l3)
    assert merged.source_id == "src-ret-unit"
    assert merged.citekey == "RetUnit2023"
    assert merged.evidence_tier == EvidenceTier.RETRACTED_BLOCKED
    assert merged.lifecycle_status == "blocked_retracted"
    assert merged.verification.retraction_status == "retracted"
    assert merged.verification.status == VerificationStatus.RETRACTED_BLOCKED
