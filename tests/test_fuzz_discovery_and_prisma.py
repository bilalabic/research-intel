"""Deterministic fixed-seed pure-pytest fuzz suite for FUZZ-10 (Discovery + PRISMA + Citations).

Zero third-party fuzzing dependencies (no Hypothesis); 100% OS-reproducible via
``random.Random(220910)`` and bounded to execute in well under 0.3 seconds.
"""

from __future__ import annotations

import math
import random
import time
import xml.etree.ElementTree as ET

from research_intel.audit.citation_context import (
    extract_sentence_window,
    infer_section_role,
    split_sentences,
)
from research_intel.discovery.orchestrator import _parse_bibtex, _parse_ris
from research_intel.export.prisma_flow import (
    export_prisma_flow,
    render_mermaid,
    render_svg,
    validate_prisma_flow_counts,
)
from research_intel.export.stats_agreement import gwet_ac1, pabak

SEED = 220910


def test_fuzz10_bibtex_and_ris_linear_time_and_total_function() -> None:
    rng = random.Random(SEED)
    bib_toks = [
        "@article{k,",
        "@inproceedings{c2024,",
        "@string{j={Journal}}",
        "title={",
        'title={12" Wafer},',
        r"title={G\"okhan \c{c}\u{g} \'e},",
        "author={{TÜBİTAK} and A and B},",
        "}",
        '"',
        '\\"',
        "year={2024}",
        "doi={10.1000/x},",
        "@",
        ",\n",
        "\r\n",
        "Türkçe şğüöçıİ",
    ]
    ris_toks = [
        "TY  - JOUR\r\n",
        "TI  - Title part ",
        "continuation line\r\n",
        "AU  - Yilmaz, Ayse\n",
        "PB  - Publisher\n",
        "JF  - Full Journal Name\n",
        "AB  - Abstract ",
        "more abstract text\r\n",
        "PY  - 2024\n",
        "ER  - \r\n",
        "N1  - yok_thesis_no: 123456\n",
        "   \n",
    ]

    t0 = time.perf_counter()
    for _ in range(400):
        bib_txt = "".join(rng.choices(bib_toks, k=rng.randint(1, 60)))
        res_b = _parse_bibtex(bib_txt)
        assert isinstance(res_b, list)
        ris_txt = "".join(rng.choices(ris_toks, k=rng.randint(1, 40)))
        res_r = _parse_ris(ris_txt)
        assert isinstance(res_r, list)

    # Adversarial 100KB unbalanced braces and repeated '@' tokens must run in linear O(N) time
    huge_braces = "@{" + "{" * 50_000 + "}" * 50_000
    huge_ats = "@" * 100_000
    assert isinstance(_parse_bibtex(huge_braces), list)
    assert isinstance(_parse_bibtex(huge_ats), list)
    assert time.perf_counter() - t0 < 1.0


def test_fuzz_asysd_dedup_hard_vetoes_and_cluster_invariants() -> None:
    from research_intel.discovery.dedup import deduplicate_records
    from research_intel.discovery.http_client import ProviderRecord
    from research_intel.schemas.catalog import CslAuthor

    rng = random.Random(SEED + 10)
    topics = [
        "Deep Learning Clinical Triage Systems",
        "Turkish Biomedical Named Entity Recognition",
        "Editorial",
        "Comment on Deep Learning Clinical Triage Systems",
        "Corrigendum",
        "Statistical Power Analysis in Meta Reviews",
    ]
    surnames = ["Yılmaz", "Yilmaz", "Kaya", "Demir", "Smith", "Jones"]
    providers = ("openalex", "crossref", "europe_pmc", "arxiv")

    for _ in range(25):
        n = rng.randint(6, 20)
        recs: list[ProviderRecord] = []
        for _idx in range(n):
            doi = f"10.1000/fuzz.{rng.randint(1, 6)}" if rng.random() < 0.65 else None
            pmid = str(30000000 + rng.randint(1, 5)) if rng.random() < 0.3 else None
            recs.append(
                ProviderRecord(
                    provider=rng.choice(providers),  # type: ignore[arg-type]
                    title=rng.choice(topics),
                    year=rng.choice([2022, 2023, 2024, None]),
                    authors=[CslAuthor(family=rng.choice(surnames), given="A.")],
                    doi=doi,
                    pmid=pmid,
                    volume=str(rng.randint(1, 4)) if rng.random() < 0.5 else None,
                    page=f"{rng.randint(1, 50)}-{rng.randint(51, 90)}"
                    if rng.random() < 0.5
                    else None,
                )
            )

        res = deduplicate_records(recs)
        # Partition invariant: every index 0..n-1 appears in exactly one cluster
        seen = [idx for clu in res.clusters for idx in clu.member_indices]
        assert sorted(seen) == list(range(n))
        # Hard-veto invariant: no cluster may contain two distinct valid DOIs or PMIDs
        for clu in res.clusters:
            dois = {recs[i].doi for i in clu.member_indices if recs[i].doi}
            pmids = {recs[i].pmid for i in clu.member_indices if recs[i].pmid}
            assert len(dois) <= 1
            assert len(pmids) <= 1


def test_fuzz_agreement_stats_invariants() -> None:
    rng = random.Random(SEED + 1)
    for _ in range(150):
        q = rng.choice((2, 3))
        table = [[rng.randint(0, 50) for _ in range(q)] for _ in range(q)]
        if sum(sum(r) for r in table) == 0:
            table[0][0] = 1
        p = pabak(table)
        g = gwet_ac1(table)
        assert math.isfinite(p["pabak"]) and -1.0 - 1e-9 <= p["pabak"] <= 1.0 + 1e-9
        assert math.isfinite(g["ac1"]) and -1.0 - 1e-9 <= g["ac1"] <= 1.0 + 1e-9
        assert math.isfinite(g["se"]) and g["se"] >= 0.0
        assert g["ci_low"] <= g["ac1"] + 1e-9 and g["ac1"] <= g["ci_high"] + 1e-9


def test_fuzz_prisma_flow_xml_escaping_and_mermaid_html_free() -> None:
    rng = random.Random(SEED + 2)
    nasty_keys = [
        '<script>alert("x")</script>',
        "wrong & <bad> 'reason' ]]> \x00\x07",
        "Türkçe_neden_ğüşiöç",
        "other_specified",
    ]
    for _ in range(40):
        db_inc = rng.randint(0, 10)
        db_exc_ft = rng.randint(0, 8)
        db_ass = db_inc + db_exc_ft
        db_not_ret = rng.randint(0, 5)
        db_sought = db_ass + db_not_ret
        db_exc_ta = rng.randint(0, 20)
        db_scr = db_sought + db_exc_ta
        db_dup = rng.randint(0, 15)
        db_id = db_scr + db_dup

        reasons = {}
        if db_exc_ft > 0:
            reasons[rng.choice(nasty_keys)] = db_exc_ft

        counts = {
            "database_register": {
                "records_identified": db_id,
                "duplicates_removed": db_dup,
                "other_removed_before_screening": 0,
                "records_awaiting_screening": 0,
                "records_screened": db_scr,
                "records_excluded_title_abstract": db_exc_ta,
                "reports_sought": db_sought,
                "reports_not_retrieved": db_not_ret,
                "reports_awaiting_assessment": 0,
                "reports_assessed": db_ass,
                "reports_excluded_fulltext": db_exc_ft,
                "reports_included": db_inc,
                "exclusion_reasons": reasons,
            },
            "other_methods": {
                "records_identified": 0,
                "duplicates_removed": 0,
                "other_removed_before_screening": 0,
                "records_awaiting_screening": 0,
                "records_screened": 0,
                "records_excluded_title_abstract": 0,
                "reports_sought": 0,
                "reports_not_retrieved": 0,
                "reports_awaiting_assessment": 0,
                "reports_assessed": 0,
                "reports_excluded_fulltext": 0,
                "reports_included": 0,
                "exclusion_reasons": {},
            },
            "studies_included": db_inc,
            "reports_of_included_studies": db_inc,
            "conflicts_pending": {"title_abstract": 0, "full_text": 0},
        }
        errs, _ = validate_prisma_flow_counts(counts)
        assert errs == []
        mmd = render_mermaid(counts)
        assert "<" not in mmd
        svg = render_svg(counts)
        root = ET.fromstring(svg.encode("utf-8"))
        assert root.tag.endswith("svg")
        res = export_prisma_flow(counts, fmt="both")
        assert res["ok"] is True


def test_fuzz_citation_context_sentence_segmentation() -> None:
    rng = random.Random(SEED + 3)
    frags = [
        "Prof. Dr. Yilmaz vd. (2024) bulgulari",
        "e.g. Smith et al. (2023) at p < 0.05",
        "bkz. Tab. 1 ve Fig. 2 vb. sonuclar",
        "Normal sentence ends here.",
        "Soru cumlesi mi?",
        "Unlem cumlesi!",
        "[@Alpha2024]",
        "   ",
    ]
    headings = [None, "", "1. Giriş", "2. Yöntem", "Results", "Tartışma", "Random 123 ###"]
    for _ in range(150):
        para = " ".join(rng.choices(frags, k=rng.randint(1, 12)))
        sents = split_sentences(para)
        assert isinstance(sents, list)
        if sents:
            win = extract_sentence_window(sents, rng.randrange(len(sents)), radius=1)
            assert isinstance(win, str) and len(win) > 0
        role = infer_section_role(rng.choice(headings))
        assert role in {
            "introduction",
            "background",
            "methods",
            "results",
            "discussion",
            "conclusion",
            "other",
        }
