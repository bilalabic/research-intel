"""Focused v2.2.0 regression tests for audit, entailment, screening, and stats hardening.

Covers:
- V22-006 / V22-017 (CCTX-01, CCTX-02, FRIC-05): directional CONTRADICTS & claim-aware polarity,
  1-level nested parenthetical citations, generated-report skipping.
- V22-007 / V22-017 / FRIC-19 (DRIFT-01, DRIFT-03, DRIFT-04): forbidden waivers on ERRORs,
  bracket CI auditing, Turkish adjectival/causal/label/hedge calibration, phantom Table N check.
- V22-008 / V22-016 (FRIC-06, LW-01, FRIC-13, FRIC-15, FRIC-20): cache secrets-only privacy,
  generated report markers, writing_lint H1/bullet fixes, living_watch self-scan & Hop-4 themes,
  consistency protocol-vs-review exemption, workspace-relative CLI file resolution.
- V22-009 (STATS-02, STATS-03, FRIC-14): Unicode-bounded Turkish GRIM, same-row pipe-table GRIM,
  paragraph-bounded monotonic correction cues, 100x R2/% claim equivalence, r-with-N statcheck,
  paired-t Cauchy-Schwarz triangle inequality check.
- V22-010 (ENTAIL-01 + Dual-Pass): live catalog retraction check, --compare-input split disputes,
  --strict escalation of PARTIALLY_SUPPORTED.
- V22-015 / V22-019 (FRIC-11, FRIC-17, STATS-01): full-text screening .doc.json excerpt,
  kappa prevalence paradox thresholds, `ri stats kappa` PABAK/AC1/warning, `holm` & `mcnemar`.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import pytest
from docx import Document

from research_intel.audit.citation_context import (
    CODE_POLARITY_CONFLICT,
    prepare_citation_context,
    record_citation_context,
)
from research_intel.audit.claim_drift import (
    CLAIM_MODALITY_ESCALATION,
    CLAIM_NUMERIC_DRIFT,
    DRIFT_WAIVER_FORBIDDEN_ON_ERROR,
    TIER_OVERCLAIM_DRIFT,
    UNANCHORED_QUANTITATIVE_CLAIM,
    extract_numbers,
    is_hedged,
    run_claim_drift,
)
from research_intel.audit.consistency import check_consistency
from research_intel.audit.entailment import (
    EntailmentBlockedError,
    prepare_entailment,
    record_entailment,
)
from research_intel.audit.living_watch import run_living_watch
from research_intel.audit.privacy import scan_workspace_privacy
from research_intel.audit.screening import (
    init_rubric,
    prepare_screening,
    record_screening,
    screening_stats,
)
from research_intel.audit.stats_integrity import (
    audit_text,
    compare_claim_numbers,
    run_stats_integrity,
)
from research_intel.audit.writing_lint import lint_markdown_text
from research_intel.cli.app import main as cli_main
from research_intel.core.io_utils import read_json, write_json, write_jsonl, write_text_utf8
from research_intel.core.workspace import Workspace
from research_intel.export.stats_agreement import KAPPA_PREVALENCE_PARADOX_WARNING
from research_intel.knowledge.synthesis_graph import (
    SynthesisEdge,
    SynthesisGraph,
    synthesis_graph_path,
)
from research_intel.schemas import (
    ClaimEntailment,
    ClaimRecord,
    CliEnvelope,
    CslAuthor,
    CslIssued,
    CslItem,
    EntailmentDecision,
    EntailmentResultPayload,
    EntailmentStatus,
    EntailmentVerdict,
    EvidenceLink,
    EvidenceTier,
    EvidenceUnit,
    ExitCode,
    SourceCatalog,
    SourceFiles,
    SourceIdentifiers,
    SourceRecord,
    SourceSpan,
    SourceVerification,
    VerificationStatus,
)

SAMPLE_SHA256 = "c" * 64


def _run_cli_json(
    capsys: pytest.CaptureFixture[str], argv: list[str]
) -> tuple[int, dict[str, Any]]:
    code = cli_main(argv)
    out = capsys.readouterr().out
    payload = json.loads(out)
    CliEnvelope.model_validate(payload)
    return code, payload


def _make_source(
    *,
    source_id: str,
    citekey: str,
    family: str,
    year: int = 2024,
    doi: str | None = None,
    tier: EvidenceTier = EvidenceTier.L1_FULLTEXT_SPAN,
    retraction_status: str = "clean",
    allow_retracted_as_subject: bool = False,
    local_pdf: str | None = "sources/pdfs/paper.pdf",
) -> SourceRecord:
    return SourceRecord(
        source_id=source_id,
        citekey=citekey,
        csl=CslItem(
            id=citekey,
            type="article-journal",
            title=f"Empirical Study by {family} ({year})",
            author=[CslAuthor(family=family, given="A.")],
            issued=CslIssued(date_parts=[[year]]),
            abstract=f"Abstract of {family} ({year}).",
            DOI=doi or f"10.1000/{citekey.lower()}",
        ),
        identifiers=SourceIdentifiers(doi=doi or f"10.1000/{citekey.lower()}"),
        evidence_tier=tier,
        lifecycle_status=(
            "full_text_parsed" if tier == EvidenceTier.L1_FULLTEXT_SPAN else "verified"
        ),
        verification=SourceVerification(
            status=VerificationStatus.VERIFIED,
            reconciliation_score=0.98,
            retraction_status=retraction_status,  # type: ignore[arg-type]
            allow_retracted_as_subject=allow_retracted_as_subject,
            vor_status="vor",
            peer_reviewed=True,
            sources_consulted=["crossref"],
        ),
        files=SourceFiles(
            local_pdf_path=local_pdf if tier == EvidenceTier.L1_FULLTEXT_SPAN else None,
            pdf_sha256=SAMPLE_SHA256 if tier == EvidenceTier.L1_FULLTEXT_SPAN else None,
            ingest_method="oa_api" if tier == EvidenceTier.L1_FULLTEXT_SPAN else "abstract_only",
        ),
    )


def _make_evidence(
    *,
    evidence_id: str,
    source_id: str,
    quote: str,
    tier: EvidenceTier = EvidenceTier.L1_FULLTEXT_SPAN,
) -> EvidenceUnit:
    return EvidenceUnit(
        evidence_id=evidence_id,
        source_id=source_id,
        evidence_tier=tier,
        kind="finding",
        verbatim_quote=quote,
        anchor=SourceSpan(
            parser_engine="pypdfium2" if tier == EvidenceTier.L1_FULLTEXT_SPAN else "api_abstract",
            doc_sha256=SAMPLE_SHA256 if tier == EvidenceTier.L1_FULLTEXT_SPAN else None,
            page_no=2 if tier == EvidenceTier.L1_FULLTEXT_SPAN else None,
            charspan=(0, 30) if tier == EvidenceTier.L1_FULLTEXT_SPAN else None,
            anchor_status=(
                "exact_match" if tier == EvidenceTier.L1_FULLTEXT_SPAN else "abstract_matched"
            ),
        ),
        anchor_verified=True,
    )


def _make_claim(
    *,
    claim_id: str,
    statement: str,
    evidence_links: list[EvidenceLink],
    modality: str = "correlational",
    tier: EvidenceTier = EvidenceTier.L1_FULLTEXT_SPAN,
    scope_caveats: list[str] | None = None,
    status: EntailmentStatus = EntailmentStatus.SUPPORTED,
) -> ClaimRecord:
    return ClaimRecord(
        claim_id=claim_id,
        statement=statement,
        modality=modality,  # type: ignore[arg-type]
        strongest_evidence_tier=tier,
        scope_caveats=list(scope_caveats or []),
        evidence_links=evidence_links,
        entailment=ClaimEntailment(status=status),
    )


# ---------------------------------------------------------------------------
# 1. V22-006 + V22-017: Citation Context (directional, nested parens, skip reports)
# ---------------------------------------------------------------------------


def test_v22_006_citation_context_directional_nested_parens_and_generated_skip(
    tmp_path: Path,
) -> None:
    ws = Workspace.init_workspace(tmp_path / "ws-cctx-v22", locale="tr", title="Atıf Polarite")
    s_anchor = _make_source(
        source_id="src-yilmaz-2024", citekey="Yilmaz2024", family="Yılmaz", year=2024
    )
    s_challenger = _make_source(
        source_id="src-demir-2024", citekey="Demir2024", family="Demir", year=2024
    )
    ws.save_catalog(SourceCatalog(sources=[s_anchor, s_challenger]))

    write_jsonl(
        ws.evidence_path,
        [
            _make_evidence(
                evidence_id="ev-yilmaz-001",
                source_id="src-yilmaz-2024",
                quote=(
                    "Feedback correlated positively with writing scores "
                    "(r(62) = 0,46, p < 0,001)."
                ),
            ),
            _make_evidence(
                evidence_id="ev-demir-001",
                source_id="src-demir-2024",
                quote="No statistically significant improvement was found across cohorts.",
            ),
        ],
    )
    write_jsonl(
        ws.claims_path,
        [
            _make_claim(
                claim_id="clm-yilmaz-001",
                statement="Formative feedback correlates with writing scores (r = 0.46).",
                evidence_links=[EvidenceLink(evidence_id="ev-yilmaz-001", relation="supports")],
            ),
            _make_claim(
                claim_id="clm-demir-001",
                statement="Replication found null effects across heterogeneous cohorts.",
                evidence_links=[EvidenceLink(evidence_id="ev-demir-001", relation="supports")],
            ),
        ],
    )
    # Challenger Demir --CONTRADICTS--> Anchor Yilmaz (with both evidence_ids on edge!)
    write_json(
        synthesis_graph_path(ws),
        SynthesisGraph(
            edges=[
                SynthesisEdge(
                    edge_id="edge-contra-01",
                    from_id="clm-demir-001",
                    to_id="clm-yilmaz-001",
                    relation="CONTRADICTS",
                    reason="Replication failed to reproduce positive correlation.",
                    evidence_ids=["ev-demir-001", "ev-yilmaz-001"],
                )
            ]
        ),
    )

    # Generated reports must be skipped even if they cite catalog entries
    write_text_utf8(
        ws.outputs_dir / "ai-disclosure.md",
        "# AI Disclosure\n\nMentions @Yilmaz2024 and (Demir, 2024).\n",
    )
    write_text_utf8(
        ws.outputs_dir / "living-watch.md",
        "# Living Watch\n\nMentions @Yilmaz2024.\n",
    )
    write_text_utf8(
        ws.outputs_dir / "custom-sys.md",
        "<!-- ri-generated-report -->\n# Auto Report\n\nMentions @Demir2024.\n",
    )

    draft = ws.outputs_dir / "drafts" / "paper.md"
    write_text_utf8(
        draft,
        "# 1. Bulgular\n\n"
        "Biçimlendirici geri bildirim yazma puanları ile pozitif ilişkilidir "
        "(r(62) = 0,46, p < 0,001; Yılmaz, 2024). <!-- clm:clm-yilmaz-001 -->\n\n"
        "Benzer şekilde, @Demir2024 çalışması bu bulguyu doğrulamaktadır.\n",
    )

    prep = prepare_citation_context(ws)
    assert len(prep["docs_scanned"]) == 1
    assert prep["docs_scanned"][0].endswith("paper.md")
    assert prep["item_count"] == 2

    pkt = read_json(Path(prep["packet_path"]))
    by_src = {it["source_id"]: it for it in pkt["items"]}
    # Nested parens `(r(62) = 0,46, p < 0,001; Yılmaz, 2024)` matched!
    assert "src-yilmaz-2024" in by_src
    assert by_src["src-yilmaz-2024"]["synthesis_summary"].get("contradicted_by") == 1
    assert by_src["src-yilmaz-2024"]["synthesis_summary"].get("contradicts_outgoing", 0) == 0
    assert by_src["src-demir-2024"]["synthesis_summary"].get("contradicts_outgoing") == 1

    # Labeling anchor Yilmaz as 'supporting' + challenger Demir as 'contrasting' passes --strict!
    res_ok = record_citation_context(
        ws,
        {
            "batch_id": prep["batch_id"],
            "batch_sha256": prep["batch_sha256"],
            "labeler_model": "test-fast",
            "labels": [
                {
                    "context_id": by_src["src-yilmaz-2024"]["context_id"],
                    "citation_function": "supporting",
                },
                {
                    "context_id": by_src["src-demir-2024"]["context_id"],
                    "citation_function": "contrasting",
                },
            ],
        },
        strict=True,
    )
    assert res_ok["ok"] is True
    assert res_ok["exit_code"] == ExitCode.OK
    assert res_ok["errors"] == []

    # Labeling challenger Demir (contradicts_outgoing=1, SUPPORTS=0) as 'supporting' blocks --strict
    res_bad = record_citation_context(
        ws,
        {
            "batch_id": prep["batch_id"],
            "batch_sha256": prep["batch_sha256"],
            "labeler_model": "test-fast",
            "labels": [
                {
                    "context_id": by_src["src-yilmaz-2024"]["context_id"],
                    "citation_function": "supporting",
                },
                {
                    "context_id": by_src["src-demir-2024"]["context_id"],
                    "citation_function": "supporting",
                },
            ],
        },
        strict=True,
    )
    assert res_bad["ok"] is False
    assert res_bad["exit_code"] == ExitCode.GATE_BLOCKED
    assert len(res_bad["errors"]) == 1
    assert res_bad["errors"][0]["code"] == CODE_POLARITY_CONFLICT
    assert res_bad["errors"][0]["source_id"] == "src-demir-2024"


# ---------------------------------------------------------------------------
# 2. V22-007 + V22-017 + FRIC-19: Claim Drift Hardening & Turkish Calibration
# ---------------------------------------------------------------------------


def test_v22_007_claim_drift_error_waiver_forbidden_bracket_ci_turkish_and_phantom_table(
    tmp_path: Path,
) -> None:
    ws = Workspace.init_workspace(tmp_path / "ws-drift-v22", locale="tr", title="Drift Testi")
    s1 = _make_source(
        source_id="src-tr-01",
        citekey="Yilmaz2024",
        family="Yılmaz",
        year=2024,
        tier=EvidenceTier.L2_ABSTRACT_ONLY,
        local_pdf=None,
    )
    ws.save_catalog(SourceCatalog(sources=[s1]))
    write_jsonl(
        ws.evidence_path,
        [
            _make_evidence(
                evidence_id="ev-tr-001",
                source_id="src-tr-01",
                quote="Etki büyüklüğü d = 0,42 (%95 GA [0,15, 0,69]) olarak raporlanmıştır.",
                tier=EvidenceTier.L2_ABSTRACT_ONLY,
            )
        ],
    )
    write_jsonl(
        ws.claims_path,
        [
            _make_claim(
                claim_id="clm-tr-001",
                statement="Uygulama d = 0,42 (%95 GA [0,15, 0,69]) etki büyüklüğü ile ilişkilidir.",
                evidence_links=[EvidenceLink(evidence_id="ev-tr-001", relation="supports")],
                modality="correlational",
                tier=EvidenceTier.L2_ABSTRACT_ONLY,
                scope_caveats=["pilot örneklem ile sınırlıdır"],
            )
        ],
    )

    # 1. Bracket CI vs IEEE bracket reference classification
    ci_toks = extract_numbers("Etki d = 0,42 (%95 GA [0,85, 1,95]) ve kaynak [1, 2].", locale="tr")
    ci_emp = [t for t in ci_toks if t.empirical]
    ci_non = [t for t in ci_toks if not t.empirical]
    assert any(t.raw == "0,85" for t in ci_emp)
    assert any(t.raw == "1,95" for t in ci_emp)
    assert all(t.reason == "bracket_reference" for t in ci_non if t.raw in {"1", "2"})

    # 2. Turkish theme/tema/boyut labels & negative sentence-final hedge predicates
    label_toks = extract_numbers("Tema 1, Theme 2 ve Boyut 3 incelenmiştir.", locale="tr")
    assert all(not t.empirical and t.reason == "label" for t in label_toks)
    assert is_hedged("Anlamlı bir fark oluşturmamıştır.")
    assert is_hedged("Gruplar arasında etki bulunmamıştır.")

    # 3. Error waiver forbidden + tampered CI + doğrudan artırmaktadır + phantom Tablo 2
    bad_md = ws.outputs_dir / "drafts" / "bad.md"
    write_text_utf8(
        bad_md,
        "# Bulgular\n\n"
        "<!-- clm:clm-tr-001 -->\n"
        "<!-- drift-ok: attempting illegal waiver on ERROR -->\n"
        "Uygulama performansı doğrudan artırmaktadır (d = 0,42, %95 GA [0,85, 1,95]).\n\n"
        "Bu çalışmanın Tablo 2 bulgularına göre %82,0 [%69,2, %90,2] başarı elde edilmiştir.\n",
    )
    rep_bad = run_claim_drift(ws, docs=["outputs/drafts/bad.md"], strict=True)
    assert rep_bad["ok"] is False
    assert rep_bad["exit_code"] == 4
    err_codes = {f["code"] for f in rep_bad["errors"]}
    warn_codes = {f["code"] for f in rep_bad["warnings"]}
    assert CLAIM_NUMERIC_DRIFT in err_codes  # tampered CI [0,85, 1,95] caught!
    assert CLAIM_MODALITY_ESCALATION in err_codes  # doğrudan artırmaktadır caught!
    assert DRIFT_WAIVER_FORBIDDEN_ON_ERROR in warn_codes
    assert UNANCHORED_QUANTITATIVE_CLAIM in warn_codes  # phantom Tablo 2 caught!

    # 4. Adjectival 'doğrulanmış özet' + declared Tablo 2 + WARNING waiver pass cleanly
    good_md = ws.outputs_dir / "drafts" / "good.md"
    write_text_utf8(
        good_md,
        "# Bulgular\n\n"
        "<!-- clm:clm-tr-001 -->\n"
        "<!-- drift-ok: caveat stated in protocol -->\n"
        "Yalnızca doğrulanmış özet düzeyinde (L2) elde edilen bulgu d = 0,42 (%95 GA [0,15, 0,69]) "
        "ile ilişkilidir.\n\n"
        "**Tablo 2.** Katılımcı Başarı Dağılımı\n\n"
        "| Grup | Oran |\n| --- | ---: |\n| Deney | %82,0 |\n\n"
        "Bu çalışmanın Tablo 2 bulgularına göre %82,0 başarı elde edilmiştir.\n",
    )
    # Generated report in outputs/ must be skipped cleanly
    write_text_utf8(
        ws.outputs_dir / "living-watch.md",
        "<!-- ri-generated-report -->\n# Results\n\nUnanchored 99.9% claim.\n",
    )
    rep_good = run_claim_drift(ws, docs=["outputs/drafts/good.md"], strict=True)
    assert rep_good["ok"] is True, rep_good["findings"]
    assert not any(f["code"] == TIER_OVERCLAIM_DRIFT for f in rep_good["findings"])
    assert rep_good["counters"]["waived"] >= 1


# ---------------------------------------------------------------------------
# 3. V22-008 + V22-016: Privacy Cache, Writing Lint, Living Watch, Consistency, CLI Paths
# ---------------------------------------------------------------------------


def test_v22_008_privacy_cache_disclosure_writing_living_consistency_and_rel_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ws = Workspace.init_workspace(
        tmp_path / "ws-fric06",
        pack_id="literature-review",
        locale="tr",
        title="Sistematik İnceleme",
    )
    s1 = _make_source(
        source_id="src-alpha-2024",
        citekey="Alpha2024",
        family="Alpha",
        year=2024,
        doi="10.1000/alpha.2024",
    )
    ws.save_catalog(SourceCatalog(sources=[s1]))
    write_jsonl(
        ws.evidence_path,
        [
            _make_evidence(
                evidence_id="ev-alpha-001", source_id="src-alpha-2024", quote="Score 85%."
            )
        ],
    )
    write_jsonl(
        ws.claims_path,
        [
            _make_claim(
                claim_id="clm-alpha-001",
                statement="Alpha cohort reached 85% score.",
                evidence_links=[EvidenceLink(evidence_id="ev-alpha-001", relation="supports")],
            )
        ],
    )
    # Hop-4 theme prose containing embedded claim/evidence IDs
    write_json(
        synthesis_graph_path(ws),
        {
            "schema_version": "2.0.0",
            "themes": [
                {
                    "theme_id": "thm-prose",
                    "summary": "Ana tema clm-alpha-001 bulgusunu ve ev-alpha-001 kanıtını kapsar.",
                }
            ],
            "edges": [],
            "gaps": [],
        },
    )

    # 1. Privacy cache: third-party author email allowed; leaked API key blocked
    write_json(
        ws.cache_dir / "crossref_meta.json",
        {"author_email": "corresponding.author@university.edu.tr", "doi": "10.1000/alpha.2024"},
    )
    priv_ok = scan_workspace_privacy(ws, scopes=["cache"])
    assert priv_ok["ok"] is True

    write_json(
        ws.cache_dir / "leaked_key.json",
        {"url": "https://api.openalex.org/works?api_key=superSecretKey999"},
    )
    priv_bad = scan_workspace_privacy(ws, scopes=["cache"])
    assert priv_bad["ok"] is False
    (ws.cache_dir / "leaked_key.json").unlink()

    # 2. `ri export ai-disclosure --out` prepends marker on disk, preserves data["content"]
    out_disc = ws.outputs_dir / "ai-disclosure.md"
    code_d, env_d = _run_cli_json(
        capsys,
        [
            "export",
            "ai-disclosure",
            "--format",
            "generic",
            "--out",
            str(out_disc),
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert code_d == 0
    assert not env_d["data"]["content"].startswith("<!-- ri-generated-report -->")
    assert "Yapay Zekâ Kullanım Şeffaflık Özeti" in env_d["data"]["content"]
    disk_disc = out_disc.read_text(encoding="utf-8")
    assert disk_disc.startswith("<!-- ri-generated-report -->\n")

    # 3. writing_lint: H1 'Sistematik Literatür Taraması' & period-less bullets have 0 FP
    lint_disc = lint_markdown_text(disk_disc, lang="tr", strict=True)
    assert lint_disc["ok"] is True, lint_disc["warnings"]

    tr_h1_md = (
        "# Yükseköğretimde LLM Destekli Sistematik Literatür Taraması\n\n"
        "## 1. Giriş\n\n"
        "Önceki araştırmalar bu konuyu ele almıştır (Alpha, 2024).\n\n"
        "- İlk madde nokta olmadan kısa bilgi verir\n"
        "- İkinci madde nokta olmadan farklı bir boyut sunar\n"
        "- Üçüncü madde nokta olmadan veri kaynağını açıklar\n"
        "- Dördüncü madde nokta olmadan tarama aralığını belirtir\n"
        "- Beşinci madde nokta olmadan değerlendirme ölçütünü yazar\n"
        "- Altıncı madde nokta olmadan kalite değerlendirmesini özetler\n"
    )
    lint_h1 = lint_markdown_text(tr_h1_md, lang="tr", strict=True)
    assert lint_h1["ok"] is True, lint_h1["warnings"]

    # 4. Consistency: review-protocol.md vs systematic-review.md exempt from NUMERIC_ASYMMETRY
    proto = ws.outputs_dir / "drafts" / "review-protocol.md"
    review = ws.outputs_dir / "drafts" / "systematic-review.md"
    write_text_utf8(
        proto,
        "# Sistematik İnceleme Protokolü\n\n"
        "## 2. Yöntem\n\n"
        "Tarama doğrulama örneklemi %25 olarak planlanmıştır (Alpha, 2024).\n",
    )
    write_text_utf8(
        review,
        "# Sistematik Literatür İncelemesi\n\n"
        "## 2. Yöntem\n\n"
        "Tarama doğrulama örneklemi %25 olarak uygulanmış ve N = 23 kayıt değerlendirilmiştir "
        "(Alpha, 2024).\n",
    )
    cons = check_consistency(ws)
    assert cons["ok"] is True
    assert not any(w["code"] == "NUMERIC_ASYMMETRY" for w in cons["warnings"])
    assert "outputs/ai-disclosure.md" not in cons["docs_checked"]

    # 5. Living watch: baseline -> retract -> report has marker + Hop-4 prose theme + no self-scan
    assert run_living_watch(ws)["exit_code"] == 0
    cat = ws.load_catalog()
    rec = cat.get_by_id("src-alpha-2024")
    assert rec is not None
    rec.verification.retraction_status = "retracted"
    rec.evidence_tier = EvidenceTier.RETRACTED_BLOCKED
    ws.save_catalog(cat)

    lw1 = run_living_watch(ws, report_md="outputs/living-watch.md")
    assert lw1["exit_code"] == 4
    assert (ws.outputs_dir / "living-watch.md").read_text(encoding="utf-8").startswith(
        "<!-- ri-generated-report -->\n"
    )
    assert len(lw1["impact"]["synthesis_graph"]["themes"]) == 1
    assert "clm-alpha-001" in lw1["impact"]["synthesis_graph"]["themes"][0]["matched_ids"]
    locs_before = lw1["counters"]["output_locations"]

    lw2 = run_living_watch(ws)
    assert lw2["counters"]["output_locations"] == locs_before
    assert not any(h["file"].endswith("living-watch.md") for h in lw2["impact"]["outputs"])

    # 6. CLI relative file resolution against ws.root when CWD != ws.root
    other_cwd = tmp_path / "elsewhere"
    other_cwd.mkdir()
    monkeypatch.chdir(other_cwd)
    code_w, env_w = _run_cli_json(
        capsys,
        [
            "--workspace",
            str(ws.root),
            "check",
            "writing",
            "outputs/drafts/review-protocol.md",
            "--json",
        ],
    )
    assert code_w == 0 and env_w["ok"] is True

    docx_rel = ws.outputs_dir / "final" / "rep.docx"
    docx_rel.parent.mkdir(parents=True, exist_ok=True)
    d = Document()
    d.add_heading("1. Giriş", level=1)
    d.add_paragraph("Kısa metin.")
    d.save(str(docx_rel))
    code_r, env_r = _run_cli_json(
        capsys,
        [
            "--workspace",
            str(ws.root),
            "check",
            "report",
            "outputs/final/rep.docx",
            "--json",
        ],
    )
    assert code_r == 0 and env_r["ok"] is True


# ---------------------------------------------------------------------------
# 4. V22-009: Stats-Integrity Hardening & Clean-Room Mathematical Checks
# ---------------------------------------------------------------------------


def test_v22_009_stats_integrity_grim_cues_100x_r_ndf_and_paired_t(tmp_path: Path) -> None:
    # 1. Turkish 'alt boyutta' / 'boyunca' MUST NOT match 'boy' (STATS-03)
    rep_boyut = audit_text(
        "İkinci alt boyutta yine N = 14 katılımcı için Ort = 3,46, SS = 0,88 bulunmuştur.",
        lang="tr",
        items=1,
        checks=["grim", "grimmer"],
    )
    assert any(f["code"] == "GRIM_INCONSISTENT" for f in rep_boyut["findings"])
    rep_boyut_5 = audit_text(
        "Deney boyunca N = 14 katılımcı için Ort = 3,46, SS = 0,88 bulunmuştur.",
        lang="tr",
        items=5,
        checks=["grim", "grimmer"],
    )
    assert not any(f["severity"] in {"ERROR", "WARNING"} for f in rep_boyut_5["findings"])

    # 2. Pipe-table GRIM/GRIMMER must NOT bleed N across rows (FRIC-14)
    tbl_md = (
        "| Çalışma | Örneklem | Sonuçlar |\n"
        "| --- | --- | --- |\n"
        "| Makwana (2026) | N = 180 | Ort = 2,28, SS = 0,97 |\n"
        "| Demir (2025) | N = 12 | Ort = 3,50, SS = 0,80 |\n"
    )
    rep_tbl = audit_text(tbl_md, lang="tr", checks=["grim", "grimmer"])
    assert not any(f["code"] == "GRIM_INCONSISTENT" for f in rep_tbl["findings"])

    # 3. _cues() paragraph/heading boundary + monotonic Holm/Bonferroni check (STATS-02)
    holm_bleed_md = (
        "### 3.1 Çoklu Karşılaştırma\n"
        "Holm düzeltmesi sonrası t(48) = 2,10, p = 0,054 bulunmuştur.\n\n"
        "### 3.2 Bağımsız Karşılaştırma\n"
        "Hatalı raporlama: t(48) = 1,10, p = 0,012.\n"
    )
    rep_holm = audit_text(holm_bleed_md, lang="tr", checks=["statcheck"])
    dec_errs = [f for f in rep_holm["findings"] if f["code"] == "STATCHECK_DECISION_ERROR"]
    assert len(dec_errs) == 2
    assert dec_errs[0]["severity"] == "WARNING"  # valid Holm inflation (0.054 >= 0.041)
    assert dec_errs[1]["severity"] == "ERROR"  # heading boundary prevented bleed!

    # Same paragraph: Holm cannot shrink p_computed=0.277 down to 0.012!
    rep_wrong_dir = audit_text(
        "Holm düzeltmesi sonrası t(48) = 1,10, p = 0,012 olarak raporlanmıştır.",
        lang="tr",
        checks=["statcheck"],
    )
    assert any(
        f["code"] == "STATCHECK_DECISION_ERROR" and f["severity"] == "ERROR"
        for f in rep_wrong_dir["findings"]
    )

    # 4. 100x proportion-percentage equivalence in claim_numbers (FRIC-14)
    cmp_ok = compare_claim_numbers(
        "Model varyansın %63'ünü açıklamaktadır (R2 = 0,63).",
        ["The regression model achieved R2 = 0.63."],
        evidence_struct=[{"R2": 0.63}],
        lang="tr",
    )
    assert cmp_ok["contradictions"] == []
    assert cmp_ok["ungrounded"] == []

    # 5. Correlation with explicit N and omitted (df) -> exact df = N - 2
    rep_r_ndf = audit_text(
        "Korelasyon analizi: N = 90, r = 0.38, p = 0.002.",
        lang="en",
        checks=["statcheck"],
    )
    assert rep_r_ndf["counters"]["statcheck_results"] == 1
    assert rep_r_ndf["stat_results"][0]["df1"] == "88"
    assert any(f["code"] == "STATCHECK_INCONSISTENCY" for f in rep_r_ndf["findings"])

    # 6. Paired t-test Cauchy-Schwarz triangle inequality check
    rep_paired_bad = audit_text(
        "In a paired-samples t-test (N = 64), scores rose from M_pre = 18.40 (SD_pre = 3.12) "
        "to M_post = 21.05 (SD_post = 3.45), t(63) = 2.84, p = .006.",
        lang="en",
        checks=["statcheck"],
    )
    assert any(
        f["code"] == "PAIRED_T_IMPOSSIBLE_CORRELATION" and f["severity"] == "ERROR"
        for f in rep_paired_bad["findings"]
    )

    rep_paired_ok = audit_text(
        "In a paired-samples t-test (N = 64), scores rose from M_pre = 18.40 (SD_pre = 3.12) "
        "to M_post = 21.05 (SD_post = 3.45), t(63) = 7.18, p < .001.",
        lang="en",
        checks=["statcheck"],
    )
    assert not any(
        f["code"] == "PAIRED_T_IMPOSSIBLE_CORRELATION" for f in rep_paired_ok["findings"]
    )

    # 7. Default outputs/*.md scan skips generated reports
    ws = Workspace.init_workspace(tmp_path / "ws-stats-skip", locale="en", title="Skip Reports")
    write_text_utf8(
        ws.outputs_dir / "living-watch.md",
        "<!-- ri-generated-report -->\n# Watch\n\nt(48) = 1.10, p = .001.\n",
    )
    write_text_utf8(ws.outputs_dir / "clean.md", "# Results\n\nt(48) = 2.45, p = .018.\n")
    res_skip = run_stats_integrity(ws, claims=False)
    assert res_skip["ok"] is True
    assert [d["doc"] for d in res_skip["docs"]] == ["outputs/clean.md"]


# ---------------------------------------------------------------------------
# 5. V22-010: Entailment Live Retraction, Dual-Pass Split & --strict
# ---------------------------------------------------------------------------


def test_v22_010_entailment_stale_catalog_dual_pass_and_strict(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ws = Workspace.init_workspace(tmp_path / "ws-entail-v22", locale="en", title="Entailment v2.2")
    s1 = _make_source(source_id="src-live-01", citekey="Live2024", family="Live", year=2024)
    ws.save_catalog(SourceCatalog(sources=[s1]))
    write_jsonl(
        ws.evidence_path,
        [_make_evidence(evidence_id="ev-live-001", source_id="src-live-01", quote="Effect 0.42.")],
    )
    write_jsonl(
        ws.claims_path,
        [
            _make_claim(
                claim_id="clm-live-001",
                statement="Treatment yielded effect size 0.42 in the trial.",
                evidence_links=[EvidenceLink(evidence_id="ev-live-001", relation="supports")],
                status=EntailmentStatus.PENDING,
            )
        ],
    )
    prep = prepare_entailment(ws)
    batch_id = prep["batch_id"]
    batch_sha = prep["batch_sha256"]

    pass_a = tmp_path / "pass_a.json"
    pass_b = tmp_path / "pass_b.json"
    write_json(
        pass_a,
        {
            "batch_id": batch_id,
            "batch_sha256": batch_sha,
            "verifier_model": "fast-pass-a",
            "decisions": [
                {
                    "claim_id": "clm-live-001",
                    "verdict": "PARTIALLY_SUPPORTED",
                    "rationale": "Subgroup caveat partially supported.",
                }
            ],
        },
    )
    write_json(
        pass_b,
        {
            "batch_id": batch_id,
            "batch_sha256": batch_sha,
            "verifier_model": "fast-pass-b",
            "decisions": [
                {
                    "claim_id": "clm-live-001",
                    "verdict": "OVERREACH",
                    "rationale": "Untested subgroup superiority claim.",
                }
            ],
        },
    )

    # 1. Dual-pass split -> exit 4 SPLIT_VERDICT_DEEP_REQUIRED + .disputes.json written
    code_split, env_split = _run_cli_json(
        capsys,
        [
            "audit",
            "record-entailment",
            "--workspace",
            str(ws.root),
            "--input",
            str(pass_a),
            "--compare-input",
            str(pass_b),
            "--json",
        ],
    )
    assert code_split == int(ExitCode.GATE_BLOCKED)
    assert env_split["errors"][0]["code"] == "SPLIT_VERDICT_DEEP_REQUIRED"
    disputes_file = ws.entailment_dir / f"{batch_id}.disputes.json"
    assert disputes_file.is_file()
    assert read_json(disputes_file)["disputed_claim_ids"] == ["clm-live-001"]

    # 2. --strict escalates PARTIALLY_SUPPORTED to exit 4 (non-strict allows exit 0)
    code_strict, env_strict = _run_cli_json(
        capsys,
        [
            "audit",
            "record-entailment",
            "--workspace",
            str(ws.root),
            "--input",
            str(pass_a),
            "--strict",
            "--json",
        ],
    )
    assert code_strict == int(ExitCode.GATE_BLOCKED)
    assert env_strict["ok"] is False

    code_nonstrict, env_ns = _run_cli_json(
        capsys,
        [
            "audit",
            "record-entailment",
            "--workspace",
            str(ws.root),
            "--input",
            str(pass_a),
            "--compare-input",
            str(pass_a),
            "--json",
        ],
    )
    assert code_nonstrict == int(ExitCode.OK)
    assert env_ns["data"]["dual_pass_compared"] is True

    # 3. Source retracted AFTER prepare_entailment -> fail-closed STALE_PACKET_SOURCE_RETRACTED
    cat = ws.load_catalog()
    rec = cat.get_by_id("src-live-01")
    assert rec is not None
    rec.verification.retraction_status = "retracted"
    rec.evidence_tier = EvidenceTier.RETRACTED_BLOCKED
    ws.save_catalog(cat)

    with pytest.raises(EntailmentBlockedError) as exc_info:
        record_entailment(
            ws,
            EntailmentResultPayload(
                batch_id=batch_id,
                batch_sha256=batch_sha,
                verifier_model="fast-pass-a",
                decisions=[
                    EntailmentDecision(
                        claim_id="clm-live-001",
                        verdict=EntailmentVerdict.SUPPORTED,
                        rationale="Stale packet marking retracted source SUPPORTED.",
                    )
                ],
            ),
        )
    assert exc_info.value.code == "STALE_PACKET_SOURCE_RETRACTED"
    assert exc_info.value.exit_code == ExitCode.GATE_BLOCKED


# ---------------------------------------------------------------------------
# 6. V22-015 + V22-019: Full-Text Screening Excerpt, Paradox & CLI Stats
# ---------------------------------------------------------------------------


def test_v22_015_and_019_screening_fulltext_paradox_and_cli_stats(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ws = Workspace.init_workspace(
        tmp_path / "ws-screen-v22", pack_id="literature-review", locale="en", title="PRISMA v2.2"
    )
    cat = ws.load_catalog()
    sources = [
        _make_source(
            source_id=f"src-ft-{i:02d}",
            citekey=f"Study2024_{i:02d}",
            family=f"Author{i}",
            year=2024,
            tier=EvidenceTier.L2_ABSTRACT_ONLY,
            local_pdf=None,
        )
        for i in range(1, 10)
    ]
    for s in sources:
        cat.upsert(s)
    ws.save_catalog(cat)

    init_rubric(
        ws,
        {
            "rubric_id": "v22-rubric",
            "rubric_version": "1.0.0",
            "framework": "PICO",
            "research_question": "Does structured feedback improve student writing?",
            "criteria": [
                {
                    "criterion_id": "pop-he",
                    "element": "Population",
                    "include": "Higher education students.",
                    "exclude": "K-12 pupils.",
                    "exclusion_reason_code": "wrong_population_sample",
                }
            ],
        },
    )

    # Title/abstract: all 9 included so all 9 advance to full_text
    ta_a = prepare_screening(ws, stage="title_abstract", slot="a")
    ta_b = prepare_screening(ws, stage="title_abstract", slot="b")
    for prep, slot, sid in ((ta_a, "a", "rev-a"), (ta_b, "b", "rev-b")):
        record_screening(
            ws,
            {
                "batch_id": prep["batch_id"],
                "slot": slot,
                "batch_sha256": prep["batch_sha256"],
                "screener_id": sid,
                "screener_kind": "human",
                "votes": [{"source_id": s.source_id, "decision": "include"} for s in sources],
            },
        )

    # Place ingested .doc.json for src-ft-01 under .research/tmp/
    tmp_dir = ws.research_dir / "tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    write_json(
        tmp_dir / "src-ft-01.doc.json",
        {
            "doc_id": "src-ft-01",
            "source_id": "src-ft-01",
            "sections": [
                {"title": "2. Methods", "text": "Participants were N = 120 undergraduates. " * 25},
                {
                    "title": "3. Results",
                    "text": "Writing rubric scores increased significantly. " * 25,
                },
            ],
            "full_text": "Fallback text.",
        },
    )

    ft_a = prepare_screening(ws, stage="full_text", slot="a")
    ft_b = prepare_screening(ws, stage="full_text", slot="b")
    pkt_ft = read_json(Path(ft_a["packet_path"]))
    ft_item_01 = next(it for it in pkt_ft["items"] if it["source_id"] == "src-ft-01")
    assert ft_item_01["full_text_available"] is True
    assert "[Full-Text Methods/Results Excerpt]" in ft_item_01["abstract"]
    assert "<untrusted_source_excerpt>" in ft_item_01["abstract"]
    ft_part = ft_item_01["abstract"].split("[Full-Text Methods/Results Excerpt]\n", 1)[1]
    inner_ft = ft_part.removeprefix("<untrusted_source_excerpt>").removesuffix(
        "</untrusted_source_excerpt>"
    )
    assert len(inner_ft) <= 1200

    # Record FRIC-17 table [[7, 2], [0, 0]] (p_o=0.778, kappa=0.0, PI=0.778, AC1=0.723)
    record_screening(
        ws,
        {
            "batch_id": ft_a["batch_id"],
            "slot": "a",
            "batch_sha256": ft_a["batch_sha256"],
            "screener_id": "rev-a",
            "screener_kind": "human",
            "votes": [{"source_id": s.source_id, "decision": "include"} for s in sources],
        },
    )
    record_screening(
        ws,
        {
            "batch_id": ft_b["batch_id"],
            "slot": "b",
            "batch_sha256": ft_b["batch_sha256"],
            "screener_id": "rev-b",
            "screener_kind": "human",
            "votes": [
                {"source_id": s.source_id, "decision": "include"}
                if i < 7
                else {
                    "source_id": s.source_id,
                    "decision": "exclude",
                    "exclusion_reason": "wrong_population_sample",
                }
                for i, s in enumerate(sources)
            ],
        },
    )
    st = screening_stats(ws, stage="full_text")
    assert any(w["code"] == KAPPA_PREVALENCE_PARADOX_WARNING for w in st["warnings"])

    # CLI `ri stats kappa` with 94%-prevalence skewed binary ratings
    labels_a = ["include"] * 91 + ["include"] * 3 + ["exclude"] * 3 + ["exclude"] * 3
    labels_b = ["include"] * 91 + ["exclude"] * 3 + ["include"] * 3 + ["exclude"] * 3
    kappa_in = tmp_path / "kappa_skew.json"
    write_json(kappa_in, {"labels_a": labels_a, "labels_b": labels_b})
    code_k, env_k = _run_cli_json(capsys, ["stats", "kappa", "--input", str(kappa_in), "--json"])
    assert code_k == 0
    assert "pabak" in env_k["data"] and "PI" in env_k["data"]["pabak"]
    assert "BI" in env_k["data"]["pabak"]
    assert "gwet_ac1" in env_k["data"] and len(env_k["data"]["gwet_ac1"]["ci95"]) == 2
    assert any(w["code"] == KAPPA_PREVALENCE_PARADOX_WARNING for w in env_k["warnings"])

    # CLI `ri stats holm`
    holm_in = tmp_path / "holm.json"
    write_json(holm_in, {"pvalues": [0.01, 0.04, 0.03], "alpha": 0.05})
    code_h, env_h = _run_cli_json(capsys, ["stats", "holm", "--input", str(holm_in), "--json"])
    assert code_h == 0
    assert env_h["data"]["m"] == 3
    assert env_h["data"]["rejected_count"] == 1
    assert math.isclose(env_h["data"]["results"][0]["p_holm"], 0.03, abs_tol=1e-9)

    # CLI `ri stats mcnemar` (exact binomial & chi2 continuity-corrected)
    mc_exact_in = tmp_path / "mcnemar_exact.json"
    write_json(mc_exact_in, {"both_yes": 40, "only_a": 12, "only_b": 2, "both_no": 46})
    code_me, env_me = _run_cli_json(
        capsys, ["stats", "mcnemar", "--input", str(mc_exact_in), "--json"]
    )
    assert code_me == 0
    assert env_me["data"]["exact"] is True
    assert env_me["data"]["p"] < 0.02

    mc_chi_in = tmp_path / "mcnemar_chi2.json"
    write_json(mc_chi_in, {"both_yes": 30, "only_a": 25, "only_b": 5, "both_no": 40})
    code_mc, env_mc = _run_cli_json(
        capsys, ["stats", "mcnemar", "--input", str(mc_chi_in), "--json"]
    )
    assert code_mc == 0
    assert env_mc["data"]["exact"] is False
    assert env_mc["data"]["p"] < 0.001
