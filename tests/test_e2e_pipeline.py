"""Full Cross-Team End-to-End Integration Suite (Wave 3, 100% offline).

Verifies end-to-end interoperability across ALL Wave 1 & Wave 2 teams:
1. Full Bilingual Research Pipeline E2E (tr + en writing lint, Zero-Key & Bearer discovery,
   Layer A verification L1/L2/L3, Turkish UTF-8 PDF ingest, anchored L1 evidence, claim,
   <50 ms Turkish-folded search, Layer B entailment bridge, CG1..CG4 PASS, all exports).
2. Real-World `ri migrate-legacy` Round-Trip (--dry-run, --out, --in-place + --rollback
   with exact byte-for-byte SHA-256 parity).
3. Real `subprocess.run` CLI UTF-8 Turkish `--stdin` Smoke Test against `.venv/Scripts/ri.exe`.
4. Global & Local Skill Install E2E (12 skills in both roots, 0 symlinks, clean workspace).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import httpx
import matplotlib
import pytest
import respx
from docx import Document
from matplotlib.backends.backend_pdf import PdfPages
from openpyxl import Workbook, load_workbook

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

from research_intel.adapters.ci_gates import (  # noqa: E402
    CANONICAL_CORE_SKILLS,
    CANONICAL_PACK_SKILLS,
    check_ci_g1_mirror_parity,
    check_ci_g2_zero_symlinks,
)
from research_intel.cli.app import main as cli_main  # noqa: E402
from research_intel.core.io_utils import (  # noqa: E402
    read_json,
    sha256_file,
    write_json,
    write_text_utf8,
)
from research_intel.core.workspace import Workspace  # noqa: E402
from research_intel.schemas import (  # noqa: E402
    CapabilityGateId,
    CliEnvelope,
    EvidenceTier,
    ExitCode,
)

ALL_12_SKILLS = sorted((*CANONICAL_CORE_SKILLS, *CANONICAL_PACK_SKILLS["tubitak-2209a"]))
ALL_16_SKILLS = sorted(
    (
        *CANONICAL_CORE_SKILLS,
        *(skill for pack_skills in CANONICAL_PACK_SKILLS.values() for skill in pack_skills),
    )
)

LEGACY_MATRIX_COLUMNS = [
    "Kaynak ID",
    "Yazar",
    "Yıl",
    "Çalışmanın başlığı",
    "Araştırma amacı",
    "Yöntem",
    "Veri/örneklem",
    "Temel bulgular",
    "Sınırlılıklar",
    "Projeyle ilişkisi",
    "DOI",
    "Doğrulama durumu",
    "Okunan kaynak",
    "Satırı hazırlayan / tarih",
]

ARXIV_E2E_XML = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom" xmlns:arxiv="http://arxiv.org/schemas/atom">
  <entry>
    <id>http://arxiv.org/abs/2501.05555v1</id>
    <published>2025-01-12T10:00:00Z</published>
    <title>Turkish Learning Disability Screening with Deterministic NLP</title>
    <summary>Evaluates screening methods for learning disabilities in Turkish classrooms.</summary>
    <author><name>Selin Kaya</name></author>
    <link href="http://arxiv.org/abs/2501.05555v1" rel="alternate" type="text/html"/>
  </entry>
</feed>
"""


def _run_cli_json(
    capsys: pytest.CaptureFixture[str], argv: list[str]
) -> tuple[int, dict[str, Any], str]:
    code = cli_main(argv)
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    CliEnvelope.model_validate(payload)
    return code, payload, captured.err


def _make_turkish_pdf(path: Path) -> Path:
    """Create a real vector PDF containing Turkish UTF-8 characters (İstanbul, öğrenme güçlüğü)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        "1. Giris ve Arastirma Baglami",
        "Istanbul ornekleminde ogrenme guclugu tanili 120 ogrenci incelenmistir.",
        "İstanbul ilindeki okullarda öğrenme güçlüğü değerlendirmesi için F1 puanı 0,88 ölçüldü.",
        "2. Yontem ve Sinirliliklar",
        "Katılımcı örneklem yalnızca tek bir büyükşehir bölgesi ile sınırlıdır ve genellenemez.",
    ]
    with PdfPages(str(path)) as pdf:
        fig = plt.figure(figsize=(8.27, 11.69))
        y = 0.88
        for line in lines:
            fig.text(0.08, y, line, fontsize=10, family="DejaVu Sans")
            y -= 0.06
        pdf.savefig(fig)
        plt.close(fig)
    return path


def _crossref_item(
    *,
    doi: str,
    title: str,
    year: int,
    family: str,
    given: str,
    venue: str,
    abstract: str,
) -> dict[str, Any]:
    return {
        "DOI": doi,
        "type": "journal-article",
        "title": [title],
        "author": [{"family": family, "given": given}],
        "published-print": {"date-parts": [[year]]},
        "container-title": [venue],
        "volume": "14",
        "issue": "2",
        "page": "101-118",
        "URL": f"https://doi.org/{doi}",
        "abstract": f"<jats:p>{abstract}</jats:p>",
    }


def _openalex_item(
    *,
    oa_id: str,
    doi: str,
    title: str,
    year: int,
    author_name: str,
    venue: str,
    abstract_words: list[str],
) -> dict[str, Any]:
    return {
        "id": oa_id,
        "doi": f"https://doi.org/{doi}",
        "title": title,
        "publication_year": year,
        "type": "article",
        "is_retracted": False,
        "authorships": [{"author": {"display_name": author_name}}],
        "primary_location": {
            "source": {"display_name": venue, "type": "journal"},
            "version": "publishedVersion",
        },
        "locations": [
            {
                "source": {"display_name": venue, "type": "journal"},
                "version": "publishedVersion",
            }
        ],
        "abstract_inverted_index": {w: [i] for i, w in enumerate(abstract_words)},
        "ids": {"openalex": oa_id, "doi": f"https://doi.org/{doi}"},
        "referenced_works": [],
        "cited_by_count": 19,
    }


def _snapshot_tree_hashes(root: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d != ".git")
        for fname in sorted(filenames):
            full = Path(dirpath) / fname
            out[full.relative_to(root).as_posix()] = sha256_file(full)
    return out


def _find_ri_executable() -> Path:
    scripts_dir = Path(sys.executable).resolve().parent
    for name in ("ri.exe", "ri"):
        cand = scripts_dir / name
        if cand.is_file():
            return cand
    raise FileNotFoundError(f"Could not locate 'ri' CLI executable under {scripts_dir}")


# ---------------------------------------------------------------------------
# 1. Full Bilingual Research Pipeline E2E
# ---------------------------------------------------------------------------


def test_e2e_full_bilingual_research_pipeline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(time, "sleep", lambda _: None)
    monkeypatch.delenv("OPENALEX_API_KEY", raising=False)

    # A. Init Turkish 2209-A workspace + verify English (--locale en) writing lint
    ws_dir = tmp_path / "e2e-tr-study"
    code, init_res, _ = _run_cli_json(
        capsys,
        [
            "init",
            str(ws_dir),
            "--pack",
            "tubitak-2209a",
            "--locale",
            "tr",
            "--title",
            "İstanbul Öğrenme Güçlüğü Kanıt Doğrulama Çalışması",
            "--json",
        ],
    )
    assert code == int(ExitCode.OK)
    assert init_res["ok"] is True
    assert init_res["capability_gates"]["CG1_WORKSPACE_VALID"] == "passed"
    ws = Workspace.open(ws_dir)

    # Verify --locale en workspace & English writing lint (catches hype & passes clean text)
    ws_en_dir = tmp_path / "e2e-en-study"
    c_en_init, _, _ = _run_cli_json(
        capsys,
        [
            "init",
            str(ws_en_dir),
            "--locale",
            "en",
            "--title",
            "Reproducible Evidence Audit",
            "--json",
        ],
    )
    assert c_en_init == int(ExitCode.OK)

    en_bad_md = ws_en_dir / "outputs" / "bad_en.md"
    write_text_utf8(
        en_bad_md,
        "## Abstract\nThis study is first in the literature and conclusively proves our claim.\n"
        "## Methods\nAppropriate methods will be used and no risks are anticipated.\n",
    )
    c_en_bad, r_en_bad, _ = _run_cli_json(
        capsys,
        [
            "check",
            "writing",
            str(en_bad_md),
            "--lang",
            "en",
            "--strict",
            "--workspace",
            str(ws_en_dir),
            "--json",
        ],
    )
    assert c_en_bad == int(ExitCode.GATE_BLOCKED)
    assert r_en_bad["data"]["locale"] == "en"
    en_warn_ids = {w["id"] for w in r_en_bad["data"]["warnings"]}
    assert {"vague-contribution", "vague-method", "risk-denial", "unqualified-proof"} <= en_warn_ids

    en_clean_md = ws_en_dir / "outputs" / "clean_en.md"
    write_text_utf8(
        en_clean_md,
        "## Abstract\n"
        "This study addresses a literature gap via a quantitative evaluation method across "
        "three work packages over 10 months to release a reproducible open-source dataset.\n\n"
        "## Introduction\n"
        "Prior evidence indicates substantial variance in screening accuracy (Cohen, 1960).\n\n"
        "## Objectives\n"
        "Achieve macro-F1 >= 0.85 across N = 120 stratified samples within 10 months.\n",
    )
    c_en_ok, r_en_ok, _ = _run_cli_json(
        capsys,
        [
            "check",
            "writing",
            str(en_clean_md),
            "--lang",
            "en",
            "--strict",
            "--workspace",
            str(ws_en_dir),
            "--json",
        ],
    )
    assert c_en_ok == int(ExitCode.OK), r_en_ok
    assert r_en_ok["data"]["warning_count"] == 0

    # B. Zero-Key mocked discovery (Crossref + Europe PMC + arXiv) + OpenAlex Bearer mocked
    doi_l1 = "10.1000/istanbul-ogrenme-2025"
    doi_l2 = "10.1000/ankara-okuma-2024"
    cr_l1 = _crossref_item(
        doi=doi_l1,
        title="İstanbul Örnekleminde Öğrenme Güçlüğü Tarama Değerlendirmesi",
        year=2025,
        family="Yılmaz",
        given="Deniz",
        venue="Türk Eğitim Bilimleri Dergisi",
        abstract="İstanbul okullarında öğrenme güçlüğü tanılı 120 öğrenci değerlendirildi.",
    )
    cr_l2 = _crossref_item(
        doi=doi_l2,
        title="Okuma Akıcılığı Ölçümünde Güvenirlik Analizi",
        year=2024,
        family="Demir",
        given="Elif",
        venue="Eğitimde Ölçme Dergisi",
        abstract="Özet bulgular 0,84 değerlendirici uyumu göstermektedir.",
    )
    oa_l1 = _openalex_item(
        oa_id="https://openalex.org/W9100000001",
        doi=doi_l1,
        title="İstanbul Örnekleminde Öğrenme Güçlüğü Tarama Değerlendirmesi",
        year=2025,
        author_name="Deniz Yılmaz",
        venue="Türk Eğitim Bilimleri Dergisi",
        abstract_words=["Istanbul", "ogrenme", "guclugu", "tarama", "F1", "0.88"],
    )
    oa_l2 = _openalex_item(
        oa_id="https://openalex.org/W9100000002",
        doi=doi_l2,
        title="Okuma Akıcılığı Ölçümünde Güvenirlik Analizi",
        year=2024,
        author_name="Elif Demir",
        venue="Eğitimde Ölçme Dergisi",
        abstract_words=["Okuma", "akiciligi", "guvenirlik", "0.84"],
    )

    with respx.mock(assert_all_mocked=True) as mock:
        mock.get("https://api.crossref.org/works").mock(
            return_value=httpx.Response(200, json={"message": {"items": [cr_l1, cr_l2]}})
        )
        mock.get("https://www.ebi.ac.uk/europepmc/webservices/rest/search").mock(
            return_value=httpx.Response(200, json={"resultList": {"result": []}})
        )
        mock.get("https://export.arxiv.org/api/query").mock(
            return_value=httpx.Response(200, text=ARXIV_E2E_XML)
        )
        c_disc, r_disc, _ = _run_cli_json(
            capsys,
            ["discover", "search", "öğrenme güçlüğü", "--workspace", str(ws.root), "--json"],
        )
    assert c_disc == int(ExitCode.OK)
    assert r_disc["data"]["count"] == 3
    assert any(w["code"] == "OPENALEX_KEYLESS_FALLBACK" for w in r_disc["warnings"])

    # Keyed OpenAlex search sends Authorization: Bearer header without leaking key
    oa_secret = "e2e-openalex-bearer-secret-999"
    monkeypatch.setenv("OPENALEX_API_KEY", oa_secret)
    with respx.mock(assert_all_mocked=True) as mock:
        oa_route = mock.get("https://api.openalex.org/works").mock(
            return_value=httpx.Response(
                200, json={"results": [oa_l1]}, headers={"X-RateLimit-Remaining": "990"}
            )
        )
        c_oa, r_oa, _ = _run_cli_json(
            capsys,
            [
                "discover",
                "search",
                "öğrenme güçlüğü",
                "--providers",
                "openalex",
                "--workspace",
                str(ws.root),
                "--json",
            ],
        )
    assert c_oa == int(ExitCode.OK)
    assert r_oa["data"]["count"] == 1
    assert oa_route.calls[0].request.headers["Authorization"] == f"Bearer {oa_secret}"
    assert oa_secret not in str(oa_route.calls[0].request.url)

    # Layer A verification -> saves two real sources into L2_ABSTRACT_ONLY
    with respx.mock(assert_all_mocked=True) as mock:
        mock.get(f"https://api.crossref.org/works/{doi_l1}").mock(
            return_value=httpx.Response(200, json={"status": "ok", "message": cr_l1})
        )
        mock.get(f"https://api.openalex.org/works/doi:{doi_l1}").mock(
            return_value=httpx.Response(200, json=oa_l1)
        )
        mock.get(f"https://doi.org/api/handles/{doi_l1}").mock(
            return_value=httpx.Response(200, json={"responseCode": 1})
        )
        mock.get(f"https://api.crossref.org/works/{doi_l2}").mock(
            return_value=httpx.Response(200, json={"status": "ok", "message": cr_l2})
        )
        mock.get(f"https://api.openalex.org/works/doi:{doi_l2}").mock(
            return_value=httpx.Response(200, json=oa_l2)
        )
        mock.get(f"https://doi.org/api/handles/{doi_l2}").mock(
            return_value=httpx.Response(200, json={"responseCode": 1})
        )

        c_v1, r_v1, _ = _run_cli_json(
            capsys,
            [
                "verify",
                "source",
                "--doi",
                doi_l1,
                "--save",
                "src-istanbul-2025",
                "--workspace",
                str(ws.root),
                "--json",
            ],
        )
        c_v2, r_v2, _ = _run_cli_json(
            capsys,
            [
                "verify",
                "source",
                "--doi",
                doi_l2,
                "--save",
                "src-ankara-2024",
                "--workspace",
                str(ws.root),
                "--json",
            ],
        )
    assert c_v1 == int(ExitCode.OK)
    assert r_v1["data"]["evidence_tier"] == EvidenceTier.L2_ABSTRACT_ONLY.value
    assert c_v2 == int(ExitCode.OK)
    assert r_v2["data"]["evidence_tier"] == EvidenceTier.L2_ABSTRACT_ONLY.value

    # Local BibTeX import -> L3_METADATA_CITED (YÖK thesis with UserAttestation)
    yok_bib = tmp_path / "yok_tez.bib"
    write_text_utf8(
        yok_bib,
        "@phdthesis{Aydin2023Tez,\n"
        "  author = {Aydın, Kemal},\n"
        "  title = {İlkokul Öğrencilerinde Öğrenme Güçlüğü Erken Tanılama},\n"
        "  school = {İstanbul Üniversitesi},\n"
        "  year = {2023},\n"
        "  yok_thesis_no = {774210}\n"
        "}\n",
    )
    c_imp, r_imp, _ = _run_cli_json(
        capsys,
        [
            "discover",
            "import",
            "--input",
            str(yok_bib),
            "--attested-by",
            "lead",
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert c_imp == int(ExitCode.OK)
    assert r_imp["data"]["evidence_tier"] == EvidenceTier.L3_METADATA_CITED.value
    assert r_imp["data"]["span_verified"] is False

    # C. Real Turkish UTF-8 PDF -> ri ingest pdf -> ri evidence add (L1) -> ri claim add
    pdf_path = _make_turkish_pdf(ws.pdfs_dir / "istanbul_2025.pdf")
    doc_json_path = tmp_path / "istanbul_doc.json"
    c_ing, r_ing, _ = _run_cli_json(
        capsys,
        [
            "ingest",
            "pdf",
            str(pdf_path),
            "--source-id",
            "src-istanbul-2025",
            "--out",
            str(doc_json_path),
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert c_ing == int(ExitCode.OK)
    assert r_ing["data"]["catalog_updated"] is True
    assert r_ing["data"]["low_text_density_warning"] is False
    parsed_doc = read_json(doc_json_path)
    assert "İstanbul" in parsed_doc["full_text"]
    assert "öğrenme güçlüğü" in parsed_doc["full_text"]

    # Add L1 full-text evidence (anchored against the real PDF) + limitation + L2 abstract evidence
    quote_l1 = (
        "İstanbul ilindeki okullarda öğrenme güçlüğü değerlendirmesi için F1 puanı 0,88 ölçüldü."
    )
    lim_quote = (
        "Katılımcı örneklem yalnızca tek bir büyükşehir bölgesi ile sınırlıdır ve genellenemez."
    )
    ev_batch_path = tmp_path / "evidence_batch.json"
    write_json(
        ev_batch_path,
        [
            {
                "evidence_id": "ev-istanbul-001",
                "source_id": "src-istanbul-2025",
                "evidence_tier": "L1_FULLTEXT_SPAN",
                "kind": "finding",
                "verbatim_quote": quote_l1,
                "structured_values": {"sample_n": 120, "f1": 0.88},
                "anchor": {"parser_engine": "pypdfium2", "anchor_status": "exact_match"},
                "anchor_verified": True,
            },
            {
                "evidence_id": "ev-istanbul-lim",
                "source_id": "src-istanbul-2025",
                "evidence_tier": "L1_FULLTEXT_SPAN",
                "kind": "limitation",
                "verbatim_quote": lim_quote,
                "anchor": {"parser_engine": "pypdfium2", "anchor_status": "exact_match"},
                "anchor_verified": True,
            },
        ],
    )
    c_ev1, r_ev1, _ = _run_cli_json(
        capsys,
        [
            "evidence",
            "add",
            "--input",
            str(ev_batch_path),
            "--doc",
            str(pdf_path),
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert c_ev1 == int(ExitCode.OK), r_ev1
    assert r_ev1["data"]["added_count"] == 2
    assert all(ev["anchor_verified"] is True for ev in r_ev1["data"]["evidence"])
    assert all(ev["evidence_tier"] == "L1_FULLTEXT_SPAN" for ev in r_ev1["data"]["evidence"])

    ev_l2_path = tmp_path / "evidence_l2.json"
    write_json(
        ev_l2_path,
        {
            "evidence_id": "ev-ankara-001",
            "source_id": "src-ankara-2024",
            "evidence_tier": "L2_ABSTRACT_ONLY",
            "kind": "abstract_summary",
            "verbatim_quote": "Özet bulgular 0,84 değerlendirici uyumu göstermektedir.",
            "structured_values": {"full_text_read": False, "span_verified": False},
            "anchor": {"parser_engine": "api_abstract", "anchor_status": "abstract_matched"},
            "anchor_verified": True,
        },
    )
    c_ev2, r_ev2, _ = _run_cli_json(
        capsys,
        ["evidence", "add", "--input", str(ev_l2_path), "--workspace", str(ws.root), "--json"],
    )
    assert c_ev2 == int(ExitCode.OK), r_ev2

    claim_path = tmp_path / "claim.json"
    write_json(
        claim_path,
        {
            "claim_id": "clm-istanbul-001",
            "statement": (
                "İstanbul örnekleminde (N = 120) öğrenme güçlüğü taraması 0,88 F1 puanı "
                "elde etmiştir; bulgu tek büyükşehir bölgesi ile sınırlıdır."
            ),
            "modality": "descriptive",
            "strongest_evidence_tier": "L1_FULLTEXT_SPAN",
            "scope_caveats": ["Tek büyükşehir örneklemi ile sınırlıdır."],
            "evidence_links": [{"evidence_id": "ev-istanbul-001", "relation": "supports"}],
        },
    )
    c_clm, r_clm, _ = _run_cli_json(
        capsys,
        ["claim", "add", "--input", str(claim_path), "--workspace", str(ws.root), "--json"],
    )
    assert c_clm == int(ExitCode.OK), r_clm

    # D. Turkish İ/i/I/ı folded search completes fast (<50 ms)
    c_srch1, r_srch1, _ = _run_cli_json(
        capsys,
        ["search", "istanbul ogrenme guclugu", "--workspace", str(ws.root), "--json"],
    )
    assert c_srch1 == int(ExitCode.OK)
    assert r_srch1["telemetry"]["elapsed_ms"] < 50.0
    hit_ids_1 = {h["record_id"] for h in r_srch1["data"]["hits"]}
    assert {"src-istanbul-2025", "ev-istanbul-001", "clm-istanbul-001"} <= hit_ids_1

    c_srch2, r_srch2, _ = _run_cli_json(
        capsys,
        ["search", "İSTANBUL ÖĞRENME GÜÇLÜĞÜ", "--workspace", str(ws.root), "--json"],
    )
    assert c_srch2 == int(ExitCode.OK)
    assert r_srch2["telemetry"]["elapsed_ms"] < 50.0
    hit_ids_2 = {h["record_id"] for h in r_srch2["data"]["hits"]}
    assert {"src-istanbul-2025", "ev-istanbul-001", "clm-istanbul-001"} <= hit_ids_2

    # E. Layer B Entailment Bridge (PowerShell 5.1 safe --input) -> CG1..CG4 PASS!
    c_prep, r_prep, _ = _run_cli_json(
        capsys,
        ["audit", "prepare-entailment", "--workspace", str(ws.root), "--json"],
    )
    assert c_prep == int(ExitCode.OK), r_prep
    batch_id = r_prep["data"]["batch_id"]
    batch_sha = r_prep["data"]["batch_sha256"]

    verdict_file = tmp_path / "verdict_utf8.json"
    write_json(
        verdict_file,
        {
            "batch_id": batch_id,
            "batch_sha256": batch_sha,
            "verifier_model": "claude-sonnet-4-6",
            "host_platform": "cli_local",
            "decisions": [
                {
                    "claim_id": "clm-istanbul-001",
                    "verdict": "SUPPORTED",
                    "tier_overclaim_ok": True,
                    "overreach_flags": [],
                    "rationale": "İstanbul F1=0,88 bulgusu ve sınırlılık birebir doğrulanmıştır.",
                }
            ],
        },
    )
    c_rec, r_rec, _ = _run_cli_json(
        capsys,
        [
            "audit",
            "record-entailment",
            "--input",
            str(verdict_file),
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert c_rec == int(ExitCode.OK), r_rec
    assert r_rec["data"]["verdict_counts"] == {"SUPPORTED": 1}

    c_gates, r_gates, _ = _run_cli_json(
        capsys,
        [
            "check",
            "gates",
            "--gate",
            ",".join(
                [
                    CapabilityGateId.CG1_WORKSPACE_VALID.value,
                    CapabilityGateId.CG2_SOURCES_VERIFIED.value,
                    CapabilityGateId.CG3_EVIDENCE_LINKED.value,
                    CapabilityGateId.CG4_CLAIMS_AUDITED.value,
                ]
            ),
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert c_gates == int(ExitCode.OK), r_gates
    assert r_gates["ok"] is True
    for gid in (
        "CG1_WORKSPACE_VALID",
        "CG2_SOURCES_VERIFIED",
        "CG3_EVIDENCE_LINKED",
        "CG4_CLAIMS_AUDITED",
    ):
        assert r_gates["capability_gates"][gid] == "passed"

    # F. All Exports: 4x ai-disclosure + prov-jsonld + bib + table xlsx + docx
    for fmt in ("tubitak-uyz", "ieee", "elsevier", "generic"):
        out_disc = tmp_path / f"disclosure_{fmt}.md"
        c_ai, r_ai, _ = _run_cli_json(
            capsys,
            [
                "export",
                "ai-disclosure",
                "--format",
                fmt,
                "--out",
                str(out_disc),
                "--workspace",
                str(ws.root),
                "--json",
            ],
        )
        assert c_ai == int(ExitCode.OK), r_ai
        assert out_disc.is_file()
        assert "claude-sonnet-4-6" in r_ai["data"]["content"]

    prov_jsonld_path = tmp_path / "provenance.jsonld"
    c_prov, r_prov, _ = _run_cli_json(
        capsys,
        [
            "export",
            "prov-jsonld",
            "--out",
            str(prov_jsonld_path),
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert c_prov == int(ExitCode.OK)
    assert r_prov["data"]["node_count"] > 0
    assert prov_jsonld_path.is_file()
    jsonld_doc = read_json(prov_jsonld_path)
    assert "@context" in jsonld_doc and "@graph" in jsonld_doc

    c_bib, r_bib, _ = _run_cli_json(
        capsys, ["export", "bib", "--workspace", str(ws.root), "--json"]
    )
    assert c_bib == int(ExitCode.OK)
    assert r_bib["data"]["entries_count"] == 3
    bib_text = ws.library_bib_path.read_text(encoding="utf-8")
    assert doi_l1 in bib_text and doi_l2 in bib_text

    xlsx_out = tmp_path / "literature_matrix.xlsx"
    c_xlsx, r_xlsx, _ = _run_cli_json(
        capsys,
        [
            "export",
            "table",
            "--format",
            "xlsx",
            "--out",
            str(xlsx_out),
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert c_xlsx == int(ExitCode.OK), r_xlsx
    assert xlsx_out.is_file()
    wb = load_workbook(xlsx_out)
    assert len(wb.sheetnames) >= 2
    wb.close()

    manuscript_md = ws.outputs_dir / "drafts" / "manuscript.md"
    write_text_utf8(
        manuscript_md,
        "# 1. Giriş\n\n"
        "İstanbul örnekleminde öğrenme güçlüğü değerlendirmeleri incelenmiştir (Yılmaz, 2025).\n\n"
        "Tablo: Örneklem özeti\n"
        "| Bölge | Örneklem | F1 |\n"
        "| --- | --- | --- |\n"
        "| İstanbul | 120 | 0,88 |\n\n"
        "Tablo 1 bulguları özetlemektedir.\n\n"
        "# Kaynaklar\n\n"
        "[[KAYNAKCA]]\n",
    )
    docx_out = ws.outputs_dir / "final" / "manuscript.docx"
    c_docx, r_docx, _ = _run_cli_json(
        capsys,
        [
            "export",
            "docx",
            str(manuscript_md),
            str(docx_out),
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert c_docx == int(ExitCode.OK), r_docx
    assert docx_out.is_file()
    assert r_docx["data"]["tables_count"] == 1
    assert r_docx["data"]["references_count"] == 1
    built_doc = Document(str(docx_out))
    full_docx_text = "\n".join(p.text for p in built_doc.paragraphs)
    assert "İstanbul" in full_docx_text
    assert doi_l1 in full_docx_text

    # Zero secret leakage across entire workspace after full pipeline run
    c_priv, r_priv, _ = _run_cli_json(
        capsys, ["check", "privacy", "--workspace", str(ws.root), "--json"]
    )
    assert c_priv == int(ExitCode.OK), r_priv


# ---------------------------------------------------------------------------
# 2. Real-World `ri migrate-legacy` Round-Trip with Exact SHA-256 Parity
# ---------------------------------------------------------------------------


def _create_legacy_2209a_project(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    write_json(
        root / "project.json",
        {
            "project": {
                "title": "İstanbul Okullarında Öğrenme Güçlüğü Erken Tanılama",
                "short_name": "istanbul-erkan-tani",
                "keywords": ["öğrenme güçlüğü", "doğrulama", "açık bilim", "değerlendirme"],
                "scientific_field": "Eğitim Bilimleri",
                "priority_area": "Yapay Zekâ ve Veri Bilimi",
                "project_type": "empirical",
            },
            "team": {
                "lead": {
                    "name": "Deniz Yılmaz",
                    "department": "Bilgisayar Mühendisliği",
                    "year": "4",
                },
                "members": [{"name": "Ece Kara", "department": "Psikoloji"}],
                "advisor": {
                    "name": "Prof. Dr. Ahmet Arslan",
                    "title": "Prof. Dr.",
                    "institution": "İstanbul Üniversitesi",
                },
            },
            "call": {"rules_file": "2209a-2026.json"},
            "timeline": {"duration_months": 10, "start": "2026-12-01"},
            "budget": {
                "total_tl": 8000,
                "items": {"Sarf Malzemesi": 5000, "Hizmet Alımı": 3000},
            },
            "documents": {
                "proposal": "report/drafts/proposal.md",
                "tybs": "report/tybs/tybs-application.md",
            },
            "checks": {
                "institution_aliases": {"TÜİK": "Türkiye İstatistik Kurumu"},
                "ethics_required": False,
            },
            "ai_tools": ["Claude Code", "Codex"],
        },
    )
    write_json(
        root / "sources" / "references.json",
        [
            {
                "id": "cohen1960",
                "type": "article",
                "authors": ["Cohen, J."],
                "year": 1960,
                "title": "A Coefficient of Agreement for Nominal Scales",
                "venue": "Educational and Psychological Measurement",
                "volume": "20",
                "issue": "1",
                "pages": "37-46",
                "doi": "10.1177/001316446002000104",
                "abstract": "Introduces kappa coefficient for nominal agreement.",
                "status": "VERIFIED",
            },
            {
                "id": "tuik2024",
                "type": "web",
                "authors": ["Türkiye İstatistik Kurumu"],
                "cite_as": "TÜİK",
                "year": 2024,
                "title": "Ulusal Eğitim İstatistikleri",
                "venue": "TÜİK",
                "url": "https://data.tuik.gov.tr/egitim",
                "status": "PUBLISHER_PAGE",
            },
        ],
    )
    (root / "sources" / "pdf").mkdir(parents=True, exist_ok=True)
    (root / "sources" / "pdf" / "cohen1960.pdf").write_bytes(b"%PDF-1.4\n%legacy-pdf-content\n")
    write_json(
        root / "sources" / "cache" / "leaked.json",
        {"url": "https://api.openalex.org/works?api_key=LEGACY_LEAK_SECRET_777"},
    )

    wb = Workbook()
    ws_sheet = wb.active
    ws_sheet.title = "Matris"
    ws_sheet.append(LEGACY_MATRIX_COLUMNS)
    ws_sheet.append(
        [
            "cohen1960",
            "Cohen, J.",
            1960,
            "A Coefficient of Agreement for Nominal Scales",
            "Nominal ölçeklerde uyumu ölçmek",
            "Şans düzeltmeli istatistiksel katsayı",
            "Kuramsal örneklem",
            "Kappa şans uyumunu düzeltir.",
            "Marjinal çarpıklığa duyarlıdır.",
            "Ana güvenirlik metriğidir.",
            "10.1177/001316446002000104",
            "VERIFIED",
            "PDF tam metin",
            "Deniz / 2026-10-10",
        ]
    )
    wb.save(root / "sources" / "literature-matrix.xlsx")

    write_text_utf8(
        root / "logs" / "ai-use-log.md",
        "# ÜYZ kullanım kaydı\n\n"
        "| Tarih | Araç / sürüm | Aşama / bölüm | Nitelik | Çıktı dosyası | İnsan doğrulaması |\n"
        "| --- | --- | --- | --- | --- | --- |\n"
        "| 2026-10-15 | Claude Sonnet 4.6 | Yöntem yazım | "
        "Dil düzenleme ogrenci@uni.edu.tr TCKN 10000000146 | "
        "report/drafts/proposal.md | Deniz 2026-10-15 |\n",
    )
    write_text_utf8(
        root / "report" / "drafts" / "proposal.md",
        "# Özet\nÖğrenci proje önerisi taslağı.\n# 4. Yöntem\nCohen (1960) kullanılacaktır.\n",
    )
    write_text_utf8(
        root / "report" / "tybs" / "tybs-application.md",
        "## Başlık\nİstanbul Okullarında Öğrenme Güçlüğü Erken Tanılama\n## Özet\nTYBS taslağı.\n",
    )
    return root


def test_e2e_migrate_legacy_round_trip_sha256_parity(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    legacy_src = _create_legacy_2209a_project(tmp_path / "legacy-v01-project")
    before_src_hashes = _snapshot_tree_hashes(legacy_src)

    # 1. --dry-run makes zero writes and preserves source byte-for-byte
    out_dir = tmp_path / "migrated-v2"
    c_dry, r_dry, _ = _run_cli_json(
        capsys,
        ["migrate-legacy", str(legacy_src), "--out", str(out_dir), "--dry-run", "--json"],
    )
    assert c_dry == int(ExitCode.OK), r_dry
    assert r_dry["data"]["dry_run"] is True
    assert not out_dir.exists()
    assert _snapshot_tree_hashes(legacy_src) == before_src_hashes

    # 2. --out creates clean schema-valid v2.0 workspace with privacy scrubbing & zero legacy cache
    c_out, r_out, _ = _run_cli_json(
        capsys,
        ["migrate-legacy", str(legacy_src), "--out", str(out_dir), "--json"],
    )
    assert c_out == int(ExitCode.OK), r_out
    assert _snapshot_tree_hashes(legacy_src) == before_src_hashes
    assert not (out_dir / "sources" / "cache").exists()

    c_doc, r_doc, _ = _run_cli_json(capsys, ["doctor", "--workspace", str(out_dir), "--json"])
    assert c_doc == int(ExitCode.OK), r_doc
    c_priv, r_priv, _ = _run_cli_json(
        capsys, ["check", "privacy", "--workspace", str(out_dir), "--json"]
    )
    assert c_priv == int(ExitCode.OK), r_priv

    # 3. --in-place + --rollback restores EXACT SHA-256 byte parity across every single file!
    inplace_dir = tmp_path / "legacy-inplace"
    shutil.copytree(legacy_src, inplace_dir)
    before_inplace_hashes = _snapshot_tree_hashes(inplace_dir)

    c_ip, r_ip, _ = _run_cli_json(
        capsys, ["migrate-legacy", str(inplace_dir), "--in-place", "--json"]
    )
    assert c_ip == int(ExitCode.OK), r_ip
    manifest_path = r_ip["data"]["backup_manifest"]
    assert manifest_path and Path(manifest_path).is_file()
    assert (inplace_dir / "workspace.json").is_file()

    c_rb, r_rb, _ = _run_cli_json(
        capsys, ["migrate-legacy", "--rollback", manifest_path, "--json"]
    )
    assert c_rb == int(ExitCode.OK), r_rb
    assert r_rb["data"]["restored_count"] == len(before_inplace_hashes)
    after_inplace_hashes = _snapshot_tree_hashes(inplace_dir)
    assert after_inplace_hashes == before_inplace_hashes


# ---------------------------------------------------------------------------
# 3. Real Subprocess CLI UTF-8 Turkish Smoke Test (.venv\Scripts\ri.exe)
# ---------------------------------------------------------------------------


def test_e2e_cli_subprocess_utf8_turkish_stdin_smoke(tmp_path: Path) -> None:
    ri_exe = _find_ri_executable()
    ws_dir = tmp_path / "subproc-utf8-ws"
    tr_title = "İstanbul'da Öğrenme Güçlüğü ve Şehir İçi Erişilebilirlik — Çğıöşüİ"
    tr_updated_title = "Güncellenmiş Başlık: İstatistiksel Öğrenme ve Çıkarım — ĞİŞÜÖÇ"

    # 1. ri init --stdin --json with Turkish UTF-8 JSON payload
    init_payload = json.dumps(
        {
            "pack_id": "tubitak-2209a",
            "locale": "tr",
            "title": tr_title,
            "project_type": "empirical_study",
        },
        ensure_ascii=False,
    ).encode("utf-8")

    proc_init = subprocess.run(
        [str(ri_exe), "init", str(ws_dir), "--stdin", "--json"],
        input=init_payload,
        capture_output=True,
        check=False,
        timeout=15,
    )
    assert proc_init.returncode == 0, proc_init.stderr.decode("utf-8", errors="replace")
    init_env = json.loads(proc_init.stdout.decode("utf-8"))
    CliEnvelope.model_validate(init_env)
    assert init_env["ok"] is True
    assert init_env["data"]["title"] == tr_title

    # 2. ri config set --stdin --json with Turkish UTF-8 JSON payload
    patch_payload = json.dumps({"title": tr_updated_title}, ensure_ascii=False).encode("utf-8")
    proc_cfg = subprocess.run(
        [str(ri_exe), "config", "set", "--workspace", str(ws_dir), "--stdin", "--json"],
        input=patch_payload,
        capture_output=True,
        check=False,
        timeout=15,
    )
    assert proc_cfg.returncode == 0, proc_cfg.stderr.decode("utf-8", errors="replace")
    cfg_env = json.loads(proc_cfg.stdout.decode("utf-8"))
    CliEnvelope.model_validate(cfg_env)
    assert cfg_env["ok"] is True
    assert cfg_env["data"]["title"] == tr_updated_title

    # 3. Verify round-trip via ri status --json subprocess
    proc_status = subprocess.run(
        [str(ri_exe), "status", "--workspace", str(ws_dir), "--json"],
        capture_output=True,
        check=False,
        timeout=15,
    )
    assert proc_status.returncode == 0, proc_status.stderr.decode("utf-8", errors="replace")
    status_env = json.loads(proc_status.stdout.decode("utf-8"))
    assert status_env["data"]["title"] == tr_updated_title


# ---------------------------------------------------------------------------
# 4. Global & Local Skill Install E2E (12 Skills, 0 Symlinks, Clean Workspace)
# ---------------------------------------------------------------------------


def test_e2e_global_and_local_skill_install_zero_symlinks(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Create clean user workspace
    user_ws = tmp_path / "clean-user-workspace"
    c_init, _, _ = _run_cli_json(
        capsys,
        ["init", str(user_ws), "--pack", "tubitak-2209a", "--locale", "tr", "--json"],
    )
    assert c_init == int(ExitCode.OK)

    # 1A. Default global install into fake home -> all 5 packs (16 skills) in BOTH roots, 0 symlinks
    fake_home = tmp_path / "fake-home"
    c_glob, r_glob, _ = _run_cli_json(
        capsys,
        ["install-skills", "--global", "--home", str(fake_home), "--json"],
    )
    assert c_glob == int(ExitCode.OK), r_glob
    assert r_glob["ok"] is True
    assert r_glob["data"]["mode"] == "global"
    assert r_glob["data"]["skills_count"] == 16

    agents_dir = fake_home / ".agents" / "skills"
    claude_dir = fake_home / ".claude" / "skills"
    assert sorted(p.name for p in agents_dir.iterdir() if p.is_dir()) == ALL_16_SKILLS
    assert sorted(p.name for p in claude_dir.iterdir() if p.is_dir()) == ALL_16_SKILLS
    assert check_ci_g1_mirror_parity(agents_dir, claude_dir).passed is True
    assert check_ci_g2_zero_symlinks(fake_home).passed is True
    for root_dir in (agents_dir, claude_dir):
        for path in root_dir.rglob("*"):
            assert not path.is_symlink(), f"Unexpected symlink: {path}"

    # 1B. Pack-filtered global install (--packs tubitak-2209a) -> exact 12 skills, 0 symlinks
    fake_home_2209a = tmp_path / "fake-home-2209a"
    c_glob_p1, r_glob_p1, _ = _run_cli_json(
        capsys,
        [
            "install-skills",
            "--global",
            "--home",
            str(fake_home_2209a),
            "--packs",
            "tubitak-2209a",
            "--json",
        ],
    )
    assert c_glob_p1 == int(ExitCode.OK), r_glob_p1
    assert r_glob_p1["ok"] is True
    assert r_glob_p1["data"]["mode"] == "global"
    assert r_glob_p1["data"]["skills_count"] == 12
    agents_dir_p1 = fake_home_2209a / ".agents" / "skills"
    claude_dir_p1 = fake_home_2209a / ".claude" / "skills"
    assert sorted(p.name for p in agents_dir_p1.iterdir() if p.is_dir()) == ALL_12_SKILLS
    assert sorted(p.name for p in claude_dir_p1.iterdir() if p.is_dir()) == ALL_12_SKILLS
    assert check_ci_g1_mirror_parity(agents_dir_p1, claude_dir_p1).passed is True
    assert check_ci_g2_zero_symlinks(fake_home_2209a).passed is True

    # User workspace MUST stay clean (0 duplicated skills!)
    assert not (user_ws / ".agents" / "skills").exists()
    assert not (user_ws / ".claude" / "skills").exists()

    # 2. Local install into a dedicated local-mode workspace -> all 12 skills + sync-adapters pass
    local_ws = tmp_path / "local-mode-workspace"
    Workspace.init_workspace(
        local_ws,
        pack_id="tubitak-2209a",
        locale="tr",
        title="Yerel Skill Dağıtım Testi",
        skill_distribution_mode="local",
    )
    c_loc, r_loc, _ = _run_cli_json(
        capsys,
        ["install-skills", "--local", "--workspace", str(local_ws), "--json"],
    )
    assert c_loc == int(ExitCode.OK), r_loc
    assert r_loc["data"]["mode"] == "local"
    assert r_loc["data"]["skills_count"] == 12
    assert check_ci_g2_zero_symlinks(local_ws).passed is True

    c_sync, r_sync, _ = _run_cli_json(
        capsys,
        ["sync-adapters", "--check", "--workspace", str(local_ws), "--json"],
    )
    assert c_sync == int(ExitCode.OK), r_sync
    assert r_sync["ok"] is True
