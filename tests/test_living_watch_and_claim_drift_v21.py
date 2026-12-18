"""Comprehensive tests for V21-043 (living-watch) and V21-044 (claim-drift)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from research_intel.audit.claim_drift import (
    CLAIM_CAVEAT_DROPPED,
    CLAIM_MODALITY_ESCALATION,
    CLAIM_NUMERIC_DRIFT,
    CLAIM_NUMERIC_ROUNDED,
    TIER_OVERCLAIM_DRIFT,
    UNANCHORED_QUANTITATIVE_CLAIM,
    run_claim_drift,
)
from research_intel.audit.living_watch import (
    CLAIM_COLLAPSED,
    CLAIM_DEGRADED,
    CLAIM_REVERIFY_NUMBERS,
    CORRECTION_NEW,
    EOC_NEW,
    REINSTATED,
    RETRACTED_NEW,
    RETRACTED_UNRESOLVED,
    SNAPSHOT_RELPATH,
    VOR_PUBLISHED,
    LivingWatchError,
    run_living_watch,
)
from research_intel.cli.app import main as cli_main
from research_intel.core.io_utils import read_json, write_json, write_jsonl, write_text_utf8
from research_intel.core.provenance import load_events
from research_intel.core.security import detect_provenance_violations
from research_intel.core.workspace import Workspace
from research_intel.schemas import (
    ClaimEntailment,
    ClaimRecord,
    CliEnvelope,
    CslAuthor,
    CslIssued,
    CslItem,
    EntailmentStatus,
    EvidenceLink,
    EvidenceTier,
    EvidenceUnit,
    SourceCatalog,
    SourceFiles,
    SourceIdentifiers,
    SourceRecord,
    SourceSpan,
    SourceVerification,
    VerificationStatus,
)

SAMPLE_SHA256 = "b" * 64


def _run_cli_json(
    capsys: pytest.CaptureFixture[str], argv: list[str]
) -> tuple[int, dict[str, Any]]:
    code = cli_main(argv)
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    CliEnvelope.model_validate(payload)
    return code, payload


def _make_source(
    *,
    source_id: str,
    citekey: str,
    family: str,
    year: int = 2023,
    doi: str | None = "10.1000/test.2023",
    tier: EvidenceTier = EvidenceTier.L1_FULLTEXT_SPAN,
    retraction_status: str = "clean",
    retraction_doi: str | None = None,
    retraction_date: str | None = None,
    retraction_source: str | None = None,
    vor_status: str = "vor",
    superseded_by_doi: str | None = None,
    allow_retracted_as_subject: bool = False,
) -> SourceRecord:
    return SourceRecord(
        source_id=source_id,
        citekey=citekey,
        csl=CslItem(
            id=citekey,
            type="article-journal",
            title=f"Study by {family} ({year}) on empirical outcomes",
            author=[CslAuthor(family=family, given="A.")],
            issued=CslIssued(date_parts=[[year]]),
            DOI=doi,
        ),
        identifiers=SourceIdentifiers(doi=doi),
        evidence_tier=tier,
        lifecycle_status=(
            "full_text_parsed" if tier == EvidenceTier.L1_FULLTEXT_SPAN else "verified"
        ),
        verification=SourceVerification(
            status=VerificationStatus.VERIFIED,
            reconciliation_score=0.95,
            retraction_status=retraction_status,  # type: ignore[arg-type]
            retraction_doi=retraction_doi,
            retraction_date=retraction_date,
            retraction_source=retraction_source,
            vor_status=vor_status,  # type: ignore[arg-type]
            superseded_by_doi=superseded_by_doi,
            allow_retracted_as_subject=allow_retracted_as_subject,
            peer_reviewed=True,
            sources_consulted=["crossref"],
        ),
        files=SourceFiles(
            local_pdf_path="sources/pdfs/p.pdf" if tier == EvidenceTier.L1_FULLTEXT_SPAN else None,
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
    structured_values: dict[str, Any] | None = None,
) -> EvidenceUnit:
    return EvidenceUnit(
        evidence_id=evidence_id,
        source_id=source_id,
        evidence_tier=tier,
        kind="finding",
        verbatim_quote=quote,
        structured_values=dict(structured_values or {}),
        anchor=SourceSpan(
            parser_engine="pypdfium2" if tier == EvidenceTier.L1_FULLTEXT_SPAN else "api_abstract",
            doc_sha256=SAMPLE_SHA256 if tier == EvidenceTier.L1_FULLTEXT_SPAN else None,
            page_no=3 if tier == EvidenceTier.L1_FULLTEXT_SPAN else None,
            charspan=(0, 40) if tier == EvidenceTier.L1_FULLTEXT_SPAN else None,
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
    evidence_ids: list[str],
    modality: str = "correlational",
    tier: EvidenceTier = EvidenceTier.L1_FULLTEXT_SPAN,
    scope_caveats: list[str] | None = None,
) -> ClaimRecord:
    return ClaimRecord(
        claim_id=claim_id,
        statement=statement,
        modality=modality,  # type: ignore[arg-type]
        strongest_evidence_tier=tier,
        scope_caveats=list(scope_caveats or []),
        evidence_links=[EvidenceLink(evidence_id=eid, relation="supports") for eid in evidence_ids],
        entailment=ClaimEntailment(status=EntailmentStatus.SUPPORTED),
    )


def _init_living_workspace(tmp_path: Path) -> Workspace:
    ws = Workspace.init_workspace(
        tmp_path / "ws-living",
        pack_id="tubitak-2209a",
        locale="en",
        title="Living Evidence Surveillance Study",
    )
    s1 = _make_source(
        source_id="src-alpha-2023",
        citekey="Alpha2023",
        family="Alpha",
        year=2023,
        doi="10.1000/alpha.2023",
    )
    s2 = _make_source(
        source_id="src-beta-2024",
        citekey="Beta2024",
        family="Beta",
        year=2024,
        doi="10.1000/beta.2024",
    )
    ws.save_catalog(SourceCatalog(sources=[s1, s2]))
    write_jsonl(
        ws.evidence_path,
        [
            _make_evidence(
                evidence_id="ev-alpha-001",
                source_id="src-alpha-2023",
                quote="Accuracy reached 87.34% (p = 0.024) on the clinical benchmark.",
            ),
            _make_evidence(
                evidence_id="ev-beta-002",
                source_id="src-beta-2024",
                quote="Secondary cohort showed 84.1% accuracy.",
            ),
        ],
    )
    write_jsonl(
        ws.claims_path,
        [
            _make_claim(
                claim_id="clm-sole-001",
                statement="Model accuracy reached 87.34% (p = 0.024) on the benchmark.",
                evidence_ids=["ev-alpha-001"],
            ),
            _make_claim(
                claim_id="clm-shared-002",
                statement="Accuracy exceeded 84% across both cohorts.",
                evidence_ids=["ev-alpha-001", "ev-beta-002"],
            ),
        ],
    )
    write_json(
        ws.knowledge_dir / "synthesis_graph.json",
        {
            "schema_version": "2.0.0",
            "themes": [{"theme_id": "thm-acc", "claim_ids": ["clm-sole-001"]}],
            "edges": [
                {
                    "edge_id": "edge-01",
                    "from_id": "clm-sole-001",
                    "to_id": "clm-shared-002",
                    "relation": "SUPPORTS",
                    "reason": "Consistent accuracy across cohorts.",
                    "evidence_ids": ["ev-alpha-001"],
                }
            ],
            "gaps": [
                {
                    "gap_id": "gap-01",
                    "statement": "External validation needed.",
                    "supporting_evidence_ids": ["ev-alpha-001"],
                    "priority": "high",
                }
            ],
        },
    )
    write_text_utf8(
        ws.outputs_dir / "drafts" / "manuscript.md",
        "# Introduction\n\n"
        "Prior work reported strong accuracy (Alpha, 2023). <!-- clm:clm-sole-001 -->\n\n"
        "# Results\n\n"
        "Combined evidence supports high accuracy (@Alpha2023; @Beta2024).\n",
    )
    return ws


# ---------------------------------------------------------------------------
# V21-043: Living Watch tests
# ---------------------------------------------------------------------------


def test_living_watch_5hop_retraction_trace_and_snapshot_deltas(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ws = _init_living_workspace(tmp_path)

    # Run 1: clean baseline -> exit 0, creates PII-free snapshot
    code, payload = _run_cli_json(
        capsys, ["--workspace", str(ws.root), "check", "living-watch", "--json"]
    )
    assert code == 0
    assert payload["ok"] is True
    assert payload["data"]["baseline_run"] is True
    assert payload["data"]["counters"]["deltas"] == 0
    snap_path = ws.root / SNAPSHOT_RELPATH
    assert snap_path.is_file()
    snap = read_json(snap_path)
    assert detect_provenance_violations(snap) == []
    assert "Study by Alpha" not in json.dumps(snap)
    assert "title" not in snap["sources"]["src-alpha-2023"]

    # Flip src-alpha-2023 to retracted in catalog.json
    cat = ws.load_catalog()
    s1 = cat.get_by_id("src-alpha-2023")
    assert s1 is not None
    s1.verification.retraction_status = "retracted"
    s1.verification.retraction_doi = "10.1000/retraction.2025"
    s1.verification.retraction_date = "2025-02-01"
    s1.verification.retraction_source = "crossref"
    s1.evidence_tier = EvidenceTier.RETRACTED_BLOCKED
    ws.save_catalog(cat)

    # Run 2: RETRACTED_NEW -> 5-hop trace + PRISMA-LSR Markdown report + Exit 4
    code, payload = _run_cli_json(
        capsys,
        [
            "--workspace",
            str(ws.root),
            "check",
            "living-watch",
            "--report-md",
            "outputs/living-watch-report.md",
            "--json",
        ],
    )
    assert code == 4
    assert payload["ok"] is False
    data = payload["data"]
    assert data["baseline_run"] is False
    assert [d["code"] for d in data["deltas"]] == [RETRACTED_NEW]

    # Hop 2: evidence
    assert [e["evidence_id"] for e in data["impact"]["evidence"]] == ["ev-alpha-001"]
    # Hop 3: clm-sole-001 collapsed (0 remaining), clm-shared-002 degraded (ev-beta-002 remains)
    claim_impacts = {c["claim_id"]: c["impact"] for c in data["impact"]["claims"]}
    assert claim_impacts == {
        "clm-sole-001": CLAIM_COLLAPSED,
        "clm-shared-002": CLAIM_DEGRADED,
    }
    # Hop 4: synthesis_graph edges/gaps/themes
    sg = data["impact"]["synthesis_graph"]
    assert len(sg["edges"]) == 1
    assert len(sg["gaps"]) == 1
    assert len(sg["themes"]) == 1
    # Hop 5: outputs/**/*.md exact section + 1-based line numbers
    hits = data["impact"]["outputs"]
    assert any(
        h["file"] == "outputs/drafts/manuscript.md"
        and h["section"] == "Introduction"
        and h["line"] == 3
        for h in hits
    )
    assert any(
        h["file"] == "outputs/drafts/manuscript.md"
        and h["section"] == "Results"
        and h["line"] == 7
        for h in hits
    )
    # PRISMA-LSR report written & provenance appended
    report_path = ws.root / "outputs" / "living-watch-report.md"
    assert report_path.is_file()
    report_md = report_path.read_text(encoding="utf-8")
    assert "PRISMA-LSR" in report_md
    assert "clm-sole-001" in report_md
    events = load_events(ws)
    assert any(ev.activity_type == "living_watch_check" for ev in events)

    # Run 3: still retracted with dependents -> RETRACTED_UNRESOLVED still fails closed (exit 4)
    res3 = run_living_watch(ws)
    assert res3["exit_code"] == 4
    assert any(d["code"] == RETRACTED_UNRESOLVED for d in res3["deltas"])

    # Run 4: reinstated -> REINSTATED (INFO, exit 0)
    cat = ws.load_catalog()
    s1 = cat.get_by_id("src-alpha-2023")
    assert s1 is not None
    s1.verification.retraction_status = "clean"
    s1.evidence_tier = EvidenceTier.L1_FULLTEXT_SPAN
    ws.save_catalog(cat)
    res4 = run_living_watch(ws)
    assert res4["exit_code"] == 0
    assert any(d["code"] == REINSTATED for d in res4["deltas"])


def test_living_watch_subject_exemption_eoc_vor_correction_and_confinement(
    tmp_path: Path,
) -> None:
    ws = _init_living_workspace(tmp_path)
    # Clean baseline
    assert run_living_watch(ws)["exit_code"] == 0

    # 1. allow_retracted_as_subject=True -> exits 0 with INFO
    cat = ws.load_catalog()
    s1 = cat.get_by_id("src-alpha-2023")
    assert s1 is not None
    s1.verification.retraction_status = "retracted"
    s1.verification.allow_retracted_as_subject = True
    s1.evidence_tier = EvidenceTier.RETRACTED_BLOCKED
    ws.save_catalog(cat)
    res_exempt = run_living_watch(ws)
    assert res_exempt["ok"] is True
    assert res_exempt["exit_code"] == 0
    assert res_exempt["deltas"][0]["exempted"] is True
    assert res_exempt["deltas"][0]["severity"] == "INFO"

    # 2. EOC_NEW & VOR_PUBLISHED: advisory by default (exit 0), exit 4 under --strict
    cat = ws.load_catalog()
    s2 = cat.get_by_id("src-beta-2024")
    assert s2 is not None
    s2.verification.retraction_status = "expression_of_concern"
    s2.verification.vor_status = "superseded_by_vor"
    s2.verification.superseded_by_doi = "10.1000/beta.vor.2025"
    ws.save_catalog(cat)
    res_strict = run_living_watch(ws, strict=True)
    assert res_strict["exit_code"] == 4
    codes = {d["code"] for d in res_strict["deltas"]}
    assert {EOC_NEW, VOR_PUBLISHED} <= codes

    # Reset snapshot to pre-beta change and test non-strict -> exit 0 warning
    (ws.root / SNAPSHOT_RELPATH).unlink()
    cat = ws.load_catalog()
    s1 = cat.get_by_id("src-alpha-2023")
    assert s1 is not None
    s1.verification.retraction_status = "corrected_notice"
    s1.verification.retraction_doi = "10.1000/corr.2025"
    s1.verification.allow_retracted_as_subject = False
    s1.evidence_tier = EvidenceTier.L1_FULLTEXT_SPAN
    ws.save_catalog(cat)
    res_warn = run_living_watch(ws, strict=False)
    assert res_warn["exit_code"] == 0
    assert CORRECTION_NEW in {d["code"] for d in res_warn["deltas"]}
    impacts = {c["claim_id"]: c["impact"] for c in res_warn["impact"]["claims"]}
    assert impacts["clm-sole-001"] == CLAIM_REVERIFY_NUMBERS

    # 3. Path escape confinement on --report-md
    with pytest.raises(LivingWatchError):
        run_living_watch(ws, report_md="../outside.md")
    with pytest.raises(LivingWatchError):
        run_living_watch(ws, report_md="outputs/report.txt")


def test_living_watch_offline_rw_cache_overlay(tmp_path: Path) -> None:
    ws = _init_living_workspace(tmp_path)
    assert run_living_watch(ws)["exit_code"] == 0

    # Place an offline Retraction Watch CSV cache flagging src-alpha-2023's DOI
    rw_csv = (
        "Record ID,Title,OriginalPaperDOI,RetractionDOI,RetractionNature,Reason,RetractionDate\n"
        "999,Study by Alpha,10.1000/alpha.2023,10.1000/rw.ret,Retraction,Data error,2025-03-01\n"
    )
    write_text_utf8(ws.cache_dir / "retraction_watch.csv", rw_csv)

    res = run_living_watch(ws, sync_retractions=True, online=False)
    assert res["exit_code"] == 4
    assert res["deltas"][0]["code"] == RETRACTED_NEW
    assert res["deltas"][0]["observed_via"] == "retraction_watch_cache"


# ---------------------------------------------------------------------------
# V21-044: Claim Drift tests (all 3 detectors + all 6 FP guardrails, EN + TR)
# ---------------------------------------------------------------------------


def _init_drift_workspace(tmp_path: Path, *, locale: str = "en") -> Workspace:
    ws = Workspace.init_workspace(
        tmp_path / f"ws-drift-{locale}",
        pack_id="tubitak-2209a",
        locale=locale,  # type: ignore[arg-type]
        title="Claim Provenance Drift Audit Test",
    )
    s_l1 = _make_source(
        source_id="src-smith-2023",
        citekey="Smith2023",
        family="Smith",
        year=2023,
        doi="10.1000/smith.2023",
        tier=EvidenceTier.L1_FULLTEXT_SPAN,
    )
    s_l2 = _make_source(
        source_id="src-yilmaz-2024",
        citekey="Yilmaz2024",
        family="Yılmaz",
        year=2024,
        doi="10.1000/yilmaz.2024",
        tier=EvidenceTier.L2_ABSTRACT_ONLY,
    )
    ws.save_catalog(SourceCatalog(sources=[s_l1, s_l2]))
    write_jsonl(
        ws.evidence_path,
        [
            _make_evidence(
                evidence_id="ev-smith-001",
                source_id="src-smith-2023",
                quote="Accuracy was 87.34% (r = -0.42, p = 0.032) in urban clinics.",
                tier=EvidenceTier.L1_FULLTEXT_SPAN,
            ),
            _make_evidence(
                evidence_id="ev-yilmaz-002",
                source_id="src-yilmaz-2024",
                quote="Özet: doğruluk %81.2 olarak raporlanmıştır (p = 0.04).",
                tier=EvidenceTier.L2_ABSTRACT_ONLY,
            ),
        ],
    )
    write_jsonl(
        ws.claims_path,
        [
            _make_claim(
                claim_id="clm-acc-001",
                statement=(
                    "Intervention is associated with 87.34% accuracy (r = -0.42, p = 0.032)."
                ),
                evidence_ids=["ev-smith-001"],
                modality="correlational",
                tier=EvidenceTier.L1_FULLTEXT_SPAN,
                scope_caveats=["limited to urban tertiary clinics"],
            ),
            _make_claim(
                claim_id="clm-tr-002",
                statement="Uygulama %81.2 doğruluk ile ilişkilidir (p = 0.04).",
                evidence_ids=["ev-yilmaz-002"],
                modality="correlational",
                tier=EvidenceTier.L2_ABSTRACT_ONLY,
                scope_caveats=["yalnızca tek merkezli örneklem"],
            ),
        ],
    )
    return ws


def test_claim_drift_all_three_detectors_and_packet(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ws = _init_drift_workspace(tmp_path, locale="en")
    draft = ws.outputs_dir / "drafts" / "results.md"
    write_text_utf8(
        draft,
        "# Results\n\n"
        "<!-- clm:clm-acc-001 -->\n"
        "The intervention causes 92.1% accuracy (r = 0.42, p < 0.001) across clinics.\n\n"
        "<!-- clm:clm-tr-002 -->\n"
        "The study conclusively proves strong effectiveness in all hospitals.\n\n"
        "Another model achieved 76.5% precision in our evaluation cohort.\n",
    )

    code, payload = _run_cli_json(
        capsys,
        [
            "--workspace",
            str(ws.root),
            "check",
            "claim-drift",
            "--docs",
            "outputs/drafts/results.md",
            "--prepare-drift-packet",
            "--json",
        ],
    )
    assert code == 4
    assert payload["ok"] is False
    data = payload["data"]
    codes = {f["code"] for f in data["findings"]}
    assert CLAIM_NUMERIC_DRIFT in codes
    assert CLAIM_MODALITY_ESCALATION in codes
    assert CLAIM_CAVEAT_DROPPED in codes
    assert TIER_OVERCLAIM_DRIFT in codes
    assert UNANCHORED_QUANTITATIVE_CLAIM in codes

    # Verify numeric subtypes caught (value_mismatch, sign_flip, p_tightened)
    subtypes = {
        f["details"].get("subtype")
        for f in data["findings"]
        if f["code"] == CLAIM_NUMERIC_DRIFT
    }
    assert {"value_mismatch", "sign_flip", "p_tightened"} <= subtypes

    # Verify drift packet written under .research/drift/
    assert data["packet_path"] is not None
    assert data["packet_path"].startswith(".research/drift/")
    pkt_file = ws.root / data["packet_path"]
    assert pkt_file.is_file()
    pkt = read_json(pkt_file)
    assert pkt["schema_version"] == "2.0.0"
    assert len(pkt["items"]) >= 3

    # Verify provenance event recorded
    events = load_events(ws)
    assert any(ev.activity_type == "claim_drift_audit" for ev in events)


def test_claim_drift_six_false_positive_guardrails_en_and_tr(tmp_path: Path) -> None:
    ws = _init_drift_workspace(tmp_path, locale="tr")
    draft = ws.outputs_dir / "drafts" / "clean_draft.md"
    write_text_utf8(
        draft,
        "# Yöntem\n\n"
        "Analizlerde alpha = 0.05, güç = 0.80 ve %95 GA kullanılmış; 2015-2025 arası "
        "6698 sayılı Kanun ve TÜBİTAK 2209-A kapsamında Tablo 3 incelenmiştir.\n\n"
        "# Bulgular\n\n"
        "<!-- clm:clm-acc-001 -->\n"
        "Smith (2023) çalışması %87.3 doğruluk ile ilişkili olduğunu önerir (p = 0.03).\n"
        "Bu çalışma kentsel üçüncü basamak kliniklerde yürütülmüştür ve 87.3% doğruluk "
        "neden olmaz, yalnızca ilişkilidir.\n\n"
        "<!-- clm:clm-tr-002 -->\n"
        "Yılmaz (2024) bulgularının %81.2 doğruluk ile ilişkili olabileceği belirtilmiştir.\n\n"
        "<!-- clm:clm-acc-001 -->\n"
        "<!-- drift-ok: illustrative sensitivity scenario -->\n"
        "Sensitivity check causes 95.0% accuracy in a hypothetical model.\n\n"
        "# Sınırlılıklar\n\n"
        "Bulgular limited to urban tertiary clinics ve yalnızca tek merkezli örneklem ile "
        "sınırlıdır.\n\n"
        "# Kaynakça\n\n"
        "Smith (2023). Accuracy causes 99.9% improvement.\n",
    )

    rep = run_claim_drift(ws, docs=["outputs/drafts/clean_draft.md"], strict=True)
    assert rep["ok"] is True
    assert rep["exit_code"] == 0
    assert rep["counters"]["errors"] == 0
    assert rep["counters"]["warnings"] == 0
    # Guardrail 1: half-ULP rounding emitted as INFO (never error)
    assert any(f["code"] == CLAIM_NUMERIC_ROUNDED for f in rep["info"])
    # Guardrail 2: References skipped
    assert rep["guardrails"]["skipped_section_sentences"] >= 1
    # Guardrail 3: non-empirical numbers whitelisted
    assert rep["guardrails"]["non_empirical_numbers"] >= 4
    # Guardrail 4: Limitations caveat inheritance
    assert rep["guardrails"]["caveat_inherited"] >= 1
    # Guardrail 6: waiver honored and logged
    assert rep["counters"]["waived"] >= 1
    assert rep["waived_items"][0]["waiver_reason"] == "illustrative sensitivity scenario"


def test_claim_drift_strict_mode_blocks_warnings_only(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ws = _init_drift_workspace(tmp_path, locale="en")
    write_text_utf8(
        ws.outputs_dir / "drafts" / "warn_only.md",
        "# Results\n\n"
        "An uncited cohort achieved 71.4% sensitivity in the experiment.\n",
    )
    code_default, payload_default = _run_cli_json(
        capsys,
        [
            "--workspace",
            str(ws.root),
            "check",
            "claim-drift",
            "--docs",
            "outputs/drafts/warn_only.md",
            "--json",
        ],
    )
    assert code_default == 0
    assert payload_default["ok"] is True
    assert payload_default["data"]["counters"]["warnings"] == 1

    code_strict, payload_strict = _run_cli_json(
        capsys,
        [
            "--workspace",
            str(ws.root),
            "check",
            "claim-drift",
            "--docs",
            "outputs/drafts/warn_only.md",
            "--strict",
            "--json",
        ],
    )
    assert code_strict == 4
    assert payload_strict["ok"] is False
