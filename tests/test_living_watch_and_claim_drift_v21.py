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
        "<!-- drift-ok: illustrative sensitivity scenario -->\n"
        "Sensitivity check yielded 95.0% accuracy in an exploratory scenario.\n\n"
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


# ---------------------------------------------------------------------------
# R23 Living-Watch, Claim-Drift & Citation-Context Regression Tests
# ---------------------------------------------------------------------------


def test_r23_014_046_052_living_watch_online_transient_sticky_pool_and_hops(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from research_intel.audit.living_watch import (
        REINSTATED,
        RETRACTED_NEW,
        RETRACTED_UNRESOLVED,
        atomic_write_text,
    )
    from research_intel.core.io_utils import write_text_utf8 as core_write_text_utf8
    from research_intel.schemas.common import ExitCode, VerificationStatus
    from research_intel.verify import service as verify_service

    # R23-052: atomic_write_text is aliased to write_text_utf8
    assert atomic_write_text is core_write_text_utf8

    ws = _init_living_workspace(tmp_path)

    # First online run observes retraction + VoR on src-alpha-2023 and clean on src-beta-2024
    seen_http_ids: set[int] = set()

    def _fake_verify_run1(
        _ws: Any, *, doi: str | None = None, http: Any = None, **_kw: Any
    ) -> Any:
        if http is not None:
            seen_http_ids.add(id(http))
        if doi == "10.1000/alpha.2023":
            ver = SimpleNamespace(
                status=VerificationStatus.RETRACTED_BLOCKED,
                retraction_status="retracted",
                retraction_doi="10.1000/retract-online",
                retraction_date="2026-06-01",
                retraction_source="crossref_update_to",
                vor_status="superseded_by_vor",
                superseded_by_doi="10.1000/alpha-vor",
            )
            return SimpleNamespace(
                exit_code=ExitCode.GATE_BLOCKED,
                record=SimpleNamespace(verification=ver),
            )
        ver = SimpleNamespace(
            status=VerificationStatus.VERIFIED,
            retraction_status="clean",
            retraction_doi=None,
            retraction_date=None,
            retraction_source=None,
            vor_status="vor",
            superseded_by_doi=None,
        )
        return SimpleNamespace(exit_code=ExitCode.OK, record=SimpleNamespace(verification=ver))

    monkeypatch.setattr(verify_service, "verify_source", _fake_verify_run1)
    r1 = run_living_watch(ws, online=True)
    # R23-046: ONE pooled AcademicHttpClient reused across all sources
    assert len(seen_http_ids) == 1
    assert r1["exit_code"] == int(ExitCode.GATE_BLOCKED)
    assert any(d["code"] == RETRACTED_NEW for d in r1["deltas"])

    # Second online run hits 429 TRANSIENT_ERROR on src-alpha-2023 -> preserves sticky retraction,
    # NEVER emits REINSTATED, and does NOT poison the snapshot!
    def _fake_verify_transient(
        _ws: Any, *, doi: str | None = None, **_kw: Any
    ) -> Any:
        if doi == "10.1000/alpha.2023":
            ver = SimpleNamespace(
                status=VerificationStatus.TRANSIENT_ERROR,
                retraction_status="unchecked",
                retraction_doi=None,
                retraction_date=None,
                retraction_source=None,
                vor_status="unknown",
                superseded_by_doi=None,
            )
            return SimpleNamespace(
                exit_code=ExitCode.TRANSIENT_ERROR,
                record=SimpleNamespace(verification=ver),
            )
        ver = SimpleNamespace(
            status=VerificationStatus.VERIFIED,
            retraction_status="clean",
            retraction_doi=None,
            retraction_date=None,
            retraction_source=None,
            vor_status="vor",
            superseded_by_doi=None,
        )
        return SimpleNamespace(exit_code=ExitCode.OK, record=SimpleNamespace(verification=ver))

    monkeypatch.setattr(verify_service, "verify_source", _fake_verify_transient)
    r2 = run_living_watch(ws, online=True)
    assert r2["ok"] is False
    assert r2["exit_code"] == int(ExitCode.GATE_BLOCKED)
    assert not any(d["code"] == REINSTATED for d in r2["deltas"])
    assert any(d["code"] == RETRACTED_UNRESOLVED for d in r2["deltas"])
    assert "src-alpha-2023" in r2["transient_failures"]

    # Snapshot preserved BOTH sticky retraction and sticky VoR
    snap = read_json(ws.root / "state/living_watch_snapshot.json")
    assert snap["sources"]["src-alpha-2023"]["retraction_status"] == "retracted"
    assert snap["sources"]["src-alpha-2023"]["superseded_by_doi"] == "10.1000/alpha-vor"

    # Offline run also preserves sticky VoR (never wiped!)
    r_off = run_living_watch(ws, online=False)
    assert r_off["exit_code"] == int(ExitCode.GATE_BLOCKED)
    snap_off = read_json(ws.root / "state/living_watch_snapshot.json")
    assert snap_off["sources"]["src-alpha-2023"]["superseded_by_doi"] == "10.1000/alpha-vor"

    # Clean workspace with transient error returns ExitCode.TRANSIENT_ERROR (3), NOT 0!
    ws_clean = _init_living_workspace(tmp_path / "ws-trans")

    def _fake_all_transient(_ws: Any, **_kw: Any) -> Any:
        raise TimeoutError("429 Too Many Requests")

    monkeypatch.setattr(verify_service, "verify_source", _fake_all_transient)
    r_tr = run_living_watch(ws_clean, online=True)
    assert r_tr["ok"] is False
    assert r_tr["exit_code"] == int(ExitCode.TRANSIENT_ERROR)


def test_r23_034_living_watch_contradicting_hop3_transitive_hop4_and_hop5(tmp_path: Path) -> None:
    ws = _init_living_workspace(tmp_path)
    # Claim where src-alpha-2023 ONLY links via relation="contradicts" while src-beta-2024 supports
    claims = [
        {
            "schema_version": "2.0.0",
            "claim_id": "clm-contra-only",
            "statement": "Intervention remains valid when contradicting study is retracted.",
            "modality": "correlational",
            "strongest_evidence_tier": "L1_FULLTEXT_SPAN",
            "scope_caveats": [],
            "evidence_links": [
                {"evidence_id": "ev-beta-002", "relation": "supports"},
                {"evidence_id": "ev-alpha-001", "relation": "contradicts"},
            ],
            "entailment": {"status": "SUPPORTED"},
        }
    ]
    write_jsonl(ws.claims_path, claims)
    # Transitive SUPPORTS/EXTENDS in synthesis_graph: src-alpha-2023 -> clm-mid -> clm-downstream
    write_json(
        ws.knowledge_dir / "synthesis_graph.json",
        {
            "schema_version": "2.0.0",
            "workspace_id": "lw-test",
            "edges": [
                {
                    "edge_id": "edge-src",
                    "from_id": "src-alpha-2023",
                    "to_id": "clm-mid-01",
                    "relation": "SUPPORTS",
                    "evidence_ids": [],
                },
                {
                    "edge_id": "edge-trans",
                    "from_id": "clm-mid-01",
                    "to_id": "clm-downstream-01",
                    "relation": "EXTENDS",
                    "evidence_ids": [],
                },
            ],
            "gaps": [],
            "themes": [],
        },
    )
    # Single-line triple-backtick code span must NOT blind subsequent citations + ASCII folded match
    cat = read_json(ws.catalog_path)
    cat["sources"][0]["csl"]["author"][0]["family"] = "Yılmaz"
    cat["sources"][0]["verification"]["retraction_status"] = "retracted"
    cat["sources"][0]["evidence_tier"] = "RETRACTED_BLOCKED"
    write_json(ws.catalog_path, cat)
    write_text_utf8(
        ws.outputs_dir / "drafts" / "paper.md",
        "# Results\n\nUse ```code``` inline.\n\nAscii cite (Yilmaz, 2023) still detected.\n",
    )

    rep = run_living_watch(ws)
    # Hop 3: contradicting source retraction MUST NOT trigger CLAIM_COLLAPSED
    clm_hits = {c["claim_id"]: c for c in rep["impact"]["claims"]}
    assert clm_hits["clm-contra-only"]["impact"] == CLAIM_REVERIFY_NUMBERS
    assert not any(e["code"] == CLAIM_COLLAPSED for e in rep["errors"])
    # Hop 4: both direct src- edge AND transitive EXTENDS edge are traced
    edge_ids = {e["edge_id"] for e in rep["impact"]["synthesis_graph"]["edges"]}
    assert {"edge-src", "edge-trans"} <= edge_ids
    # Hop 5: single-line ```code``` did not blind following ASCII Yilmaz (2023) citation
    assert any(h["match_kind"] == "author_year" for h in rep["impact"]["outputs"])


def test_r23_017_003_034_claim_drift_pvalue_algebra_fences_redos_and_linguistics(
    tmp_path: Path,
) -> None:
    import time
    from decimal import Decimal

    from research_intel.audit.claim_drift import (
        _PARAM_BEFORE_RE,
        _STAT_BEFORE_RE,
        audit_document,
        causal_markers,
        certainty_markers,
        compare_numbers,
        extract_numbers,
        load_knowledge_context,
        section_role,
    )

    # 1. Sound p-value interval-containment algebra R <= D
    def _p(text: str) -> Any:
        toks = [t for t in extract_numbers(text, locale="en") if t.kind == "p_value"]
        assert len(toks) == 1
        return toks[0]

    assert compare_numbers(_p("p > 0.05"), _p("p = 0.01")) == "mismatch"
    assert compare_numbers(_p("p < 0.10"), _p("p > 0.05")) == "p_tightened"
    assert compare_numbers(_p("p < 0.05"), _p("p = 0.05")) == "p_tightened"
    assert compare_numbers(_p("p = 0.0001"), _p("p < 0.05")) == "p_tightened"
    assert compare_numbers(_p("p = 0.046"), _p("p = 0.05")) == "p_tightened"
    assert compare_numbers(_p("p > 0.05"), _p("p > 0.50")) == "p_consistent"

    # 2. ReDoS bounds (< 1.0s CI-safe on 20k spaces)
    t0 = time.perf_counter()
    assert _PARAM_BEFORE_RE.search("power" + " " * 20_000 + "!") is None
    assert _STAT_BEFORE_RE.search("mean" + " " * 20_000 + "!") is None
    assert (time.perf_counter() - t0) < 1.0

    # 3. TR morphology (-abil/-ama/-nmamış/-mayacak), EN without-doubt & TR -%12,5
    assert causal_markers("Egzersiz strese yol açabilir ve neden olamaz.") == []
    assert causal_markers("Bu etki soruna neden olmayacaktır.") == []
    assert certainty_markers("Nedensellik henüz kanıtlanmamıştır.") == []
    assert certainty_markers("These findings prove the effect without doubt.") != []
    neg_pct = extract_numbers("Azalma -%12,5 olarak ölçülmüştür.", locale="tr")
    assert any(t.kind == "percent" and t.value == Decimal("-12.5") for t in neg_pct)
    assert section_role("4. Discussion and Limitations") == "discussion"
    assert section_role("5. Tartışma ve Sınırlılıklar") == "discussion"

    # 4. Fenced waiver ignored, single-line ```x``` safe, unclosed <!-- bounded,
    #    <!-- ri-generated-report --> on manuscript.md NOT skipped, contrast clause not immunized
    ws = _init_drift_workspace(tmp_path, locale="en")
    ctx = load_knowledge_context(ws)
    tricky = (
        "<!-- ri-generated-report -->\n"
        "# Results\n\n"
        "```md\n<!-- drift-ok: forged inside code block -->\n```\n"
        "Use ```inline``` then report 99.1% accuracy (Smith, 2023). <!-- clm:clm-acc-001 -->\n\n"
        "<!-- unclosed comment typo\n"
        "Although prior studies found an association, our data prove intervention causes gains "
        "(Smith, 2023). <!-- clm:clm-acc-001 -->\n"
    )
    rep = audit_document(tricky, ctx, file_label="outputs/drafts/manuscript.md")
    codes = {f["code"] for f in rep["findings"]}
    assert CLAIM_NUMERIC_DRIFT in codes
    assert CLAIM_MODALITY_ESCALATION in codes
    assert rep["waived_items"] == []


def test_r23_017_034_citation_context_confinement_symmetry_and_ghosts(tmp_path: Path) -> None:
    from research_intel.audit.citation_context import (
        CODE_METHOD_NO_FULLTEXT,
        CODE_ONE_SIDED_SYNTHESIS,
        CODE_POLARITY_CONFLICT,
        CitationContextError,
        prepare_citation_context,
        record_citation_context,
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
    from research_intel.schemas.common import EvidenceTier, VerificationStatus
    from research_intel.schemas.evidence import EvidenceUnit, SourceSpan

    ws = Workspace.init_workspace(tmp_path / "ws-cctx", pack_id="journal-article", locale="tr")
    sha = "a" * 64
    cat = SourceCatalog(
        sources=[
            SourceRecord(
                source_id="src-ylm-24",
                citekey="Yilmaz2024",
                csl=CslItem(
                    id="Yilmaz2024",
                    type="article-journal",
                    title="Yılmaz Çalışması",
                    author=[CslAuthor(family="Yılmaz", given="A.")],
                    issued=CslIssued(date_parts=[[2024]]),
                    DOI="10.1000/ylm24",
                ),
                identifiers=SourceIdentifiers(doi="10.1000/ylm24"),
                files=SourceFiles(local_pdf_path="sources/pdfs/missing.pdf", pdf_sha256=sha),
                verification=SourceVerification(
                    status=VerificationStatus.VERIFIED,
                    retraction_status="clean",
                ),
                evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
            ),
            SourceRecord(
                source_id="src-vdb-24",
                citekey="VanDerBerg2024",
                csl=CslItem(
                    id="VanDerBerg2024",
                    type="article-journal",
                    title="Compound Surname Study",
                    author=[CslAuthor(family="van der Berg", given="J.")],
                    issued=CslIssued(date_parts=[[2024]]),
                    DOI="10.1000/vdb24",
                ),
                identifiers=SourceIdentifiers(doi="10.1000/vdb24"),
                files=SourceFiles(),
                verification=SourceVerification(
                    status=VerificationStatus.VERIFIED,
                    retraction_status="clean",
                ),
                evidence_tier=EvidenceTier.L2_ABSTRACT_ONLY,
            ),
        ]
    )
    ws.save_catalog(cat)
    write_jsonl(
        ws.evidence_path,
        [
            EvidenceUnit(
                evidence_id="ev-ylm-01",
                source_id="src-ylm-24",
                kind="finding",
                verbatim_quote="Yılmaz pozitif etki buldu.",
                evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
                anchor_verified=True,
                anchor=SourceSpan(page_no=1, anchor_status="exact_match"),
            ),
            EvidenceUnit(
                evidence_id="ev-vdb-01",
                source_id="src-vdb-24",
                kind="finding",
                verbatim_quote="van der Berg found null effect.",
                evidence_tier=EvidenceTier.L2_ABSTRACT_ONLY,
                anchor_verified=False,
                anchor=SourceSpan(anchor_status="abstract_matched"),
                structured_values={"full_text_read": False, "span_verified": False},
            ),
        ],
    )
    write_jsonl(
        ws.claims_path,
        [
            {
                "schema_version": "2.0.0",
                "claim_id": "clm-ylm-01",
                "statement": "Yılmaz çalışması pozitif etki raporlamıştır.",
                "modality": "correlational",
                "strongest_evidence_tier": "L1_FULLTEXT_SPAN",
                "evidence_links": [{"evidence_id": "ev-ylm-01", "relation": "supports"}],
            },
            {
                "schema_version": "2.0.0",
                "claim_id": "clm-vdb-01",
                "statement": "van der Berg çalışması sıfır etki bulmuştur.",
                "modality": "correlational",
                "strongest_evidence_tier": "L2_ABSTRACT_ONLY",
                "evidence_links": [{"evidence_id": "ev-vdb-01", "relation": "supports"}],
            },
        ],
    )
    # clm-vdb-01 --CONTRADICTS--> clm-ylm-01
    write_json(
        ws.knowledge_dir / "synthesis_graph.json",
        {
            "schema_version": "2.0.0",
            "edges": [
                {
                    "edge_id": "edge-c-01",
                    "from_id": "clm-vdb-01",
                    "to_id": "clm-ylm-01",
                    "relation": "CONTRADICTS",
                    "reason": "van der Berg found null effect contradicting Yılmaz.",
                    "evidence_ids": ["ev-vdb-01"],
                }
            ],
            "gaps": [],
            "themes": [],
        },
    )

    # 1. --docs outside workspace rejected (DOC_PATH_ESCAPE)
    outside = tmp_path / "outside_cctx.md"
    write_text_utf8(outside, "# Results\nYılmaz (2024) test.\n")
    with pytest.raises(CitationContextError) as exc_esc:
        prepare_citation_context(ws, docs=[outside])
    assert exc_esc.value.code == "DOC_PATH_ESCAPE"

    # 2. Single-line ```x```, Turkish possessive Yılmaz'ın (2024), compound van der Berg (2024),
    #    nonexistent local_pdf_path, symmetric CONTRADICTS (to_sids citing from_id), no +-1 bleed
    draft = ws.outputs_dir / "drafts" / "manuscript.md"
    write_text_utf8(
        draft,
        "<!-- ri-generated-report -->\n"
        "# Methods\n\n"
        "Use ```inline``` first.\n\n"
        "Yılmaz'ın (2024) önerdiği yöntem kullanıldı. <!-- clm:clm-vdb-01 --> "
        "Benzer şekilde van der Berg (2024) protokolü incelendi.\n",
    )
    prep = prepare_citation_context(ws, docs=[draft])
    assert prep["item_count"] == 2
    pkt = read_json(Path(prep["packet_path"]))
    by_sid = {it["source_id"]: it for it in pkt["items"]}
    # Nonexistent sources/pdfs/missing.pdf -> full_text_available MUST be False
    assert by_sid["src-ylm-24"]["full_text_available"] is False

    # Label Yılmaz (citing clm-vdb-01, reversed direction of CONTRADICTS!) as supporting +
    # van der Berg as method_borrowed -> catches symmetric polarity conflict & missing fulltext
    rec1 = record_citation_context(
        ws,
        {
            "batch_id": prep["batch_id"],
            "batch_sha256": prep["batch_sha256"],
            "labeler_model": "claude-haiku-4-5",
            "labels": [
                {
                    "context_id": by_sid["src-ylm-24"]["context_id"],
                    "citation_function": "supporting",
                    "confidence": 0.9,
                    "rationale": "Cites Yılmaz to support clm-vdb-01.",
                },
                {
                    "context_id": by_sid["src-vdb-24"]["context_id"],
                    "citation_function": "method_borrowed",
                    "confidence": 0.9,
                    "rationale": "Borrows protocol from van der Berg.",
                },
            ],
        },
        strict=True,
    )
    assert rec1["ok"] is False
    assert any(e["code"] == CODE_POLARITY_CONFLICT for e in rec1["errors"])
    assert any(w["code"] == CODE_METHOD_NO_FULLTEXT for w in rec1["warnings"])
    assert any(w["code"] == CODE_ONE_SIDED_SYNTHESIS for w in rec1["warnings"])

    # 3. Re-auditing same doc clears stale ghost contrasting records (no ONE_SIDED_SYNTHESIS mask)
    write_text_utf8(draft, "# Discussion\n\nYılmaz'ın (2024) bulgusu tartışıldı.\n")
    prep2 = prepare_citation_context(ws, docs=[draft])
    rec2 = record_citation_context(
        ws,
        {
            "batch_id": prep2["batch_id"],
            "batch_sha256": prep2["batch_sha256"],
            "labeler_model": "claude-haiku-4-5",
            "labels": [
                {
                    "context_id": prep2["context_ids"][0],
                    "citation_function": "contrasting",
                    "confidence": 0.9,
                    "rationale": "Contrasting view.",
                }
            ],
        },
    )
    assert not any(w["code"] == CODE_ONE_SIDED_SYNTHESIS for w in rec2["warnings"])

    # Now revise line numbers and relabel as background -> ghost 'contrasting' MUST be purged!
    write_text_utf8(draft, "# Discussion\n\n\n\nYılmaz'ın (2024) bulgusu yalnızca arka plandır.\n")
    prep3 = prepare_citation_context(ws, docs=[draft])
    rec3 = record_citation_context(
        ws,
        {
            "batch_id": prep3["batch_id"],
            "batch_sha256": prep3["batch_sha256"],
            "labeler_model": "claude-haiku-4-5",
            "labels": [
                {
                    "context_id": prep3["context_ids"][0],
                    "citation_function": "background",
                    "confidence": 0.9,
                    "rationale": "Background mention only.",
                }
            ],
        },
    )
    assert any(w["code"] == CODE_ONE_SIDED_SYNTHESIS for w in rec3["warnings"])

