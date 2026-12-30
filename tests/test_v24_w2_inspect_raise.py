"""Wave 2C (v2.4) tests: Cochrane 2026 INSPECT-SR, 11/11 appraisal.schema.json, GRADE Auto-OIS,
OpenAlex ORCID/ROR & advisory citation integrity, unbiased active-learning prevalence
(Horvitz-Thompson / SRS / Chapman-Chao + --random-sample), AI-vs-Human RAISE screening
validation (Sens/Spec/NPV/FNR + Wilson 95% CI), and RAISE 2025/2026 AI transparency export.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import jsonschema
import pytest

from research_intel.adapters.sync import find_engine_root
from research_intel.audit.appraisal import (
    AppraisalBlockedError,
    AppraisalError,
    analyze_citation_integrity,
    build_study_appraisal,
    compute_grade_ois,
    compute_inspect_sr_overall,
    evaluate_grade_certainty,
    load_appraisals,
    record_appraisal,
    seed_inspect_sr_checks,
)
from research_intel.audit.priority_screening import (
    compute_stopping_telemetry,
    estimate_unbiased_prevalence,
)
from research_intel.audit.screening import (
    init_rubric,
    prepare_screening,
    record_screening,
    resolve_screening,
    screening_stats,
)
from research_intel.cli.app import main as cli_main
from research_intel.core.io_utils import write_json
from research_intel.core.provenance import (
    export_ai_disclosure,
    record_event,
    verify_provenance_chain,
)
from research_intel.core.stats_primitives import wilson_ci
from research_intel.core.workspace import Workspace
from research_intel.discovery.openalex import (
    normalize_orcid,
    normalize_ror,
    parse_openalex_work,
)
from research_intel.export.meta_analysis import run_meta_analysis
from research_intel.schemas.appraisal import (
    INSPECT_SR_DOMAINS,
    TOOL_ALLOWED_JUDGMENTS,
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
from research_intel.schemas.common import (
    SCHEMA_VERSION,
    CliEnvelope,
    EvidenceTier,
    ExitCode,
    VerificationStatus,
)

REPO_ROOT = find_engine_root()


def _run_cli_json(
    capsys: pytest.CaptureFixture[str], argv: list[str]
) -> tuple[int, dict[str, Any]]:
    code = cli_main(argv)
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    CliEnvelope.model_validate(payload)
    return code, payload


def _make_source(
    source_id: str,
    citekey: str,
    *,
    title: str = "Clinical Trial Evaluation",
    abstract: str | None = "Randomized cohort with verified outcomes (t(48) = 2.45, p = .018).",
    url: str | None = "https://nature.com/articles/demo-001",
    tier: EvidenceTier = EvidenceTier.L1_FULLTEXT_SPAN,
    lifecycle: str = "verified",
    retraction_status: str = "clean",
    allow_retracted_as_subject: bool = False,
    peer_reviewed: bool | None = True,
    vor_status: str = "vor",
    issues: list[str] | None = None,
    authors: list[CslAuthor] | None = None,
    openalex_id: str | None = None,
) -> SourceRecord:
    return SourceRecord(
        source_id=source_id,
        citekey=citekey,
        csl=CslItem(
            id=citekey,
            type="article-journal",
            title=title,
            author=(
                authors
                if authors is not None
                else [CslAuthor(family="Yilmaz", given="Ayse")]
            ),
            issued=CslIssued(date_parts=[[2025]]),
            container_title="Journal of Clinical Methods",
            DOI=f"10.1000/{source_id}",
            URL=url,
            abstract=abstract,
        ),
        identifiers=SourceIdentifiers(
            doi=f"10.1000/{source_id}",
            openalex_id=openalex_id,
        ),
        evidence_tier=tier,
        lifecycle_status=lifecycle,  # type: ignore[arg-type]
        verification=SourceVerification(
            status=(
                VerificationStatus.RETRACTED_BLOCKED
                if tier == EvidenceTier.RETRACTED_BLOCKED
                else (
                    VerificationStatus.UNVERIFIED
                    if tier == EvidenceTier.UNVERIFIED_BLOCKED
                    else VerificationStatus.VERIFIED
                )
            ),
            reconciliation_score=0.98,
            retraction_status=retraction_status,  # type: ignore[arg-type]
            allow_retracted_as_subject=allow_retracted_as_subject,
            vor_status=vor_status,  # type: ignore[arg-type]
            peer_reviewed=peer_reviewed,
            sources_consulted=["crossref", "openalex"],
            issues=list(issues or []),
        ),
        files=SourceFiles(ingest_method="oa_api"),
    )


def _demo_rubric() -> dict[str, Any]:
    return {
        "rubric_id": "v24-raise-rubric",
        "rubric_version": "1.0.0",
        "framework": "PICO",
        "research_question": "Does machine learning triage improve ICU sepsis recognition?",
        "criteria": [
            {
                "criterion_id": "pop-icu",
                "element": "Population",
                "include": "Adult ICU sepsis patients.",
                "exclude": "Animal or non-clinical studies.",
                "exclusion_reason_code": "wrong_population_sample",
            }
        ],
    }


# ---------------------------------------------------------------------------
# 1. Cochrane 2026 INSPECT-SR 4-Domain Engine, Auto-Seeding & 11th JSON Schema
# ---------------------------------------------------------------------------


def test_inspect_sr_rollup_schema_and_auto_seeding(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert SCHEMA_VERSION == "2.0.0"
    assert [spec[1] for spec in INSPECT_SR_DOMAINS] == [
        "post_publication_notices",
        "study_governance_and_conduct",
        "text_and_figures",
        "study_results",
    ]
    assert TOOL_ALLOWED_JUDGMENTS["inspect_sr"] == (
        "low_concerns",
        "some_concerns",
        "serious_concerns",
        "not_applicable",
    )

    # Deterministic 4-domain overall rollup
    assert compute_inspect_sr_overall(["low_concerns"] * 4) == ("low_concerns", [])
    assert compute_inspect_sr_overall(
        ["low_concerns", "not_applicable", "low_concerns", "low_concerns"]
    ) == ("low_concerns", [])
    ov_one, adv_one = compute_inspect_sr_overall(
        ["low_concerns", "some_concerns", "low_concerns", "low_concerns"]
    )
    assert ov_one == "some_concerns" and adv_one == []

    ov_multi, adv_multi = compute_inspect_sr_overall(
        ["some_concerns", "some_concerns", "low_concerns", "low_concerns"],
        substantially_lower_confidence=False,
    )
    assert ov_multi == "some_concerns" and len(adv_multi) == 1

    ov_esc, adv_esc = compute_inspect_sr_overall(
        ["some_concerns", "some_concerns", "low_concerns", "low_concerns"],
        substantially_lower_confidence=True,
    )
    assert ov_esc == "serious_concerns" and len(adv_esc) == 1

    ov_ser, _ = compute_inspect_sr_overall(
        ["low_concerns", "low_concerns", "serious_concerns", "low_concerns"]
    )
    assert ov_ser == "serious_concerns"

    ov_na, adv_na = compute_inspect_sr_overall(["not_applicable"] * 4)
    assert ov_na == "not_applicable" and len(adv_na) == 1

    with pytest.raises(AppraisalError):
        compute_inspect_sr_overall(["low_concerns"] * 3)

    # Build with slug aliases + judgment aliases
    rec, _ = build_study_appraisal(
        {
            "source_id": "src-ins001",
            "tool": "inspect_sr",
            "domains": {
                "post_publication_notices": "no_concerns",
                "study_governance_and_conduct": "some_concerns",
                "text_and_figures": "low",
                "study_results": "na",
            },
        }
    )
    assert rec.tool == "inspect_sr"
    assert [d.domain_id for d in rec.domains] == ["D1", "D2", "D3", "D4"]
    assert [d.judgment for d in rec.domains] == [
        "low_concerns",
        "some_concerns",
        "low_concerns",
        "not_applicable",
    ]
    assert all(d.category == "trustworthiness" for d in rec.domains)
    assert rec.overall_judgment == "some_concerns"

    # 11th Canonical JSON Schema Draft 2020-12 parity & live validation
    schema_path = REPO_ROOT / "specs" / "schemas" / "appraisal.schema.json"
    assert schema_path.is_file()
    raw_bytes = schema_path.read_bytes()
    assert not raw_bytes.startswith(b"\xef\xbb\xbf")
    assert b"\r" not in raw_bytes
    schema_text = raw_bytes.decode("utf-8")
    schema = json.loads(schema_text)
    assert schema_text == json.dumps(schema, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    assert schema["$schema"] == "https://json-schema.org/draft/2020-12/schema"
    assert schema["$id"] == "https://research-intel.local/specs/schemas/appraisal.schema.json"
    jsonschema.Draft202012Validator.check_schema(schema)

    validator = jsonschema.Draft202012Validator(schema)
    dumped = rec.model_dump(mode="json", by_alias=True)
    validator.validate(dumped)
    bad = dict(dumped)
    bad["__unexpected__"] = 1
    with pytest.raises(jsonschema.ValidationError):
        validator.validate(bad)

    # Workspace auto-seeding from Retraction / Hijacked / Tortured Phrases / Forensics signals
    ws = Workspace.init_workspace(
        tmp_path / "ws-inspect", pack_id="literature-review", locale="en", title="INSPECT-SR Study"
    )
    clean_src = _make_source("src-clean01", "Clean2025")
    suspect_src = _make_source(
        "src-susp01",
        "Suspect2025",
        url="https://wulfeniajournal.at/articles/fake-99",
        abstract=(
            "We trained profound learning and irregular woodland classifiers. "
            "The primary endpoint showed t(48) = 0.45, p = .001 across arms."
        ),
        peer_reviewed=False,
        vor_status="preprint_only",
        issues=["Author mismatch between Crossref and PDF header"],
    )
    retracted_src = _make_source(
        "src-retr01",
        "Retracted2023",
        tier=EvidenceTier.RETRACTED_BLOCKED,
        lifecycle="blocked_retracted",
        retraction_status="retracted",
    )
    ws.save_catalog(SourceCatalog(sources=[clean_src, suspect_src, retracted_src]))

    seeded_clean = seed_inspect_sr_checks(ws, "src-clean01")
    assert seeded_clean["eligible_for_synthesis"] is True
    assert seeded_clean["overall_judgment"] == "low_concerns"
    assert [d["judgment"] for d in seeded_clean["domains"]] == ["low_concerns"] * 4

    seeded_suspect = seed_inspect_sr_checks(ws, "src-susp01")
    by_d = {d["domain_id"]: d for d in seeded_suspect["domains"]}
    assert by_d["D1"]["judgment"] == "serious_concerns"  # Hijacked Journal match
    assert by_d["D2"]["judgment"] == "some_concerns"  # preprint + verification issue
    assert by_d["D3"]["judgment"] == "serious_concerns"  # 2 tortured phrases
    assert by_d["D4"]["judgment"] == "serious_concerns"  # statcheck decision error
    assert seeded_suspect["overall_judgment"] == "serious_concerns"
    assert len(seeded_suspect["signals"]["hijacked_journal_matches"]) == 1
    assert seeded_suspect["signals"]["tortured_phrases_count"] >= 2
    assert seeded_suspect["signals"]["forensics_error_count"] >= 1

    # Retracted source seeds D1=serious_concerns, but record_appraisal still fails closed (exit 4)!
    seeded_ret = seed_inspect_sr_checks(ws, "src-retr01")
    assert seeded_ret["eligible_for_synthesis"] is False
    assert seeded_ret["domains"][0]["judgment"] == "serious_concerns"
    with pytest.raises(AppraisalBlockedError) as exc_ret:
        record_appraisal(ws, seeded_ret["payload"], tool="inspect_sr")
    assert exc_ret.value.exit_code == ExitCode.GATE_BLOCKED

    # Record via Python API (tool="inspect_sr") & CLI (`ri appraisal record --tool inspect_sr`)
    rec_res = record_appraisal(ws, seeded_suspect["payload"], tool="inspect_sr")
    assert rec_res["appraisal"]["tool"] == "inspect_sr"
    assert rec_res["appraisal"]["overall_judgment"] == "serious_concerns"

    code_cli, env_cli = _run_cli_json(
        capsys,
        [
            "appraisal",
            "record",
            "--tool",
            "inspect_sr",
            "--source-id",
            "src-clean01",
            "--auto-seed",
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert code_cli == int(ExitCode.OK), env_cli
    assert env_cli["data"]["appraisal"]["tool"] == "inspect_sr"
    assert env_cli["data"]["appraisal"]["overall_judgment"] == "low_concerns"
    assert "seeded_signals" in env_cli["data"]

    code_ls, env_ls = _run_cli_json(
        capsys,
        ["appraisal", "list", "--tool", "inspect_sr", "--workspace", str(ws.root), "--json"],
    )
    assert code_ls == int(ExitCode.OK), env_ls
    assert env_ls["data"]["count"] == 2
    assert env_ls["data"]["summary"]["high_risk_share"] == 0.5
    assert len(load_appraisals(ws, tool="inspect_sr")) == 2

    # Plotting inspect_sr-only ledger fails cleanly with exit 2 (never KeyError)
    code_pl, env_pl = _run_cli_json(
        capsys,
        [
            "appraisal",
            "plot",
            "--traffic-light-out",
            str(tmp_path / "figs" / "tl.png"),
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert code_pl == int(ExitCode.USAGE_ERROR)
    assert env_pl["errors"][0]["code"] == "APPRAISAL_PLOT_ERROR"


# ---------------------------------------------------------------------------
# 2. GRADE Automatic OIS Calculation & CLI --auto-ois
# ---------------------------------------------------------------------------


def test_grade_auto_ois_continuous_binary_and_cli(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Continuous two-arm SMD: d=0.50, alpha=0.05, power=0.80 -> 2*ceil(2*(1.96+0.8416)^2/0.25)=126
    ois_smd = compute_grade_ois(effect_size=0.50, alpha=0.05, power=0.80, i2_percent=50.0)
    assert ois_smd["method"] == "continuous_smd_two_arm"
    assert ois_smd["ois"] == 126
    assert ois_smd["heterogeneity_adjusted_ris"] == 252  # 126 / (1 - 0.50)

    # Binary two-proportion: baseline_risk=0.20, rrr=0.25 -> p0=0.20, p1=0.15
    ois_bin = compute_grade_ois(baseline_risk=0.20, rrr=0.25, alpha=0.05, power=0.80)
    assert ois_bin["method"] == "binary_two_proportion"
    assert 1700 <= ois_bin["ois"] <= 1900  # standard ~906/arm -> ~1812 total

    # Auto-OIS inside evaluate_grade_certainty triggers -1 imprecision when n < OIS
    small_meta = run_meta_analysis(
        [
            {"study_id": "src-s1", "yi": 0.48, "sei": 0.14, "n": 30},
            {"study_id": "src-s2", "yi": 0.52, "sei": 0.13, "n": 32},
            {"study_id": "src-s3", "yi": 0.50, "sei": 0.12, "n": 34},
        ],
        measure="smd",
        estimator="reml",
    )
    g_no_ois = evaluate_grade_certainty(
        outcome_name="Small-sample efficacy",
        study_design="rct",
        meta_result=small_meta,
        auto_ois=False,
    )
    g_auto_ois = evaluate_grade_certainty(
        outcome_name="Small-sample efficacy",
        study_design="rct",
        meta_result=small_meta,
        auto_ois=True,
    )
    imp_no = next(d for d in g_no_ois.downgrades if d.domain == "imprecision")
    imp_yes = next(d for d in g_auto_ois.downgrades if d.domain == "imprecision")
    assert imp_no.applied_adjustment == 0
    assert imp_yes.applied_adjustment == -1  # n=96 < OIS ~126
    assert imp_yes.metrics["ois_auto_computed"] is True
    assert imp_yes.metrics["ois_unmet"] is True

    # CLI `ri appraisal grade --auto-ois`
    grade_in = tmp_path / "grade_ois.json"
    write_json(
        grade_in,
        {
            "outcome_name": "Small-sample efficacy",
            "study_design": "rct",
            "meta_result": small_meta,
        },
    )
    code_g, env_g = _run_cli_json(
        capsys,
        ["appraisal", "grade", "--input", str(grade_in), "--auto-ois", "--json"],
    )
    assert code_g == int(ExitCode.OK), env_g
    imp_cli = next(
        d for d in env_g["data"]["outcome"]["downgrades"] if d["domain"] == "imprecision"
    )
    assert imp_cli["applied_adjustment"] == -1
    assert imp_cli["metrics"]["ois_auto_computed"] is True

    # Regression: direct compute_grade_ois(mid=...) rejects zero, negative, NaN, Inf, and bool
    for bad_mid in (0.0, -0.25, float("nan"), float("inf"), float("-inf"), True, False):
        with pytest.raises(AppraisalError) as exc_mid:
            compute_grade_ois(mid=bad_mid)
        assert exc_mid.value.code == "INVALID_OIS_PARAMETERS"
    ois_mid = compute_grade_ois(mid=0.50, alpha=0.05, power=0.80)
    assert ois_mid["ois"] == 126
    assert ois_mid["effect_source"] == "mid"


# ---------------------------------------------------------------------------
# 3. OpenAlex ORCID & ROR Preservation + Advisory Citation Integrity
# ---------------------------------------------------------------------------


def test_openalex_orcid_ror_preservation_and_citation_integrity() -> None:
    assert normalize_orcid("0000-0002-1825-0097") == "https://orcid.org/0000-0002-1825-0097"
    assert normalize_orcid("http://orcid.org/0000-0002-1825-009x") == (
        "https://orcid.org/0000-0002-1825-009X"
    )
    assert normalize_orcid("not-an-orcid") is None

    assert normalize_ror("03YRM5C26") == "https://ror.org/03yrm5c26"
    assert normalize_ror("http://ror.org/03yrm5c26/") == "https://ror.org/03yrm5c26"
    assert normalize_ror("invalid-ror") is None

    oa_work = {
        "id": "https://openalex.org/W4200001234",
        "doi": "https://doi.org/10.1000/oa.orcid.1",
        "display_name": "ORCID and ROR Preservation in Evidence Synthesis",
        "publication_year": 2025,
        "type": "article",
        "authorships": [
            {
                "author": {
                    "display_name": "Ayse Yilmaz",
                    "orcid": "http://orcid.org/0000-0002-1825-0097",
                },
                "institutions": [
                    {"display_name": "METU", "ror": "https://ror.org/014weej12"},
                    {"display_name": "METU Duplicate", "ror": "014WEEJ12"},
                    {"display_name": "ITU", "ror": "https://ror.org/059636586"},
                ],
            },
            {
                "author": {"display_name": "Mehmet Kaya", "orcid": None},
                "institutions": [],
            },
        ],
        "primary_location": {"source": {"display_name": "Open Metascience"}},
        "referenced_works": ["https://openalex.org/W4200009999"],
    }
    rec = parse_openalex_work(oa_work)
    assert rec is not None
    assert len(rec.authors) == 2

    a0 = rec.authors[0].model_dump(mode="json")
    assert a0["family"] == "Yilmaz"
    assert a0["orcid"] == "https://orcid.org/0000-0002-1825-0097"
    assert a0["ror"] == "https://ror.org/014weej12"
    assert a0["rors"] == ["https://ror.org/014weej12", "https://ror.org/059636586"]

    # Author without ORCID/ROR has zero extra keys
    a1 = rec.authors[1].model_dump(mode="json")
    assert "orcid" not in a1 and "ror" not in a1 and "rors" not in a1

    # Round-trip through SourceCatalog validates cleanly against catalog.schema.json
    src_obj = _make_source(
        "src-oa0001",
        "Yilmaz2025OA",
        authors=rec.authors,
        openalex_id="W4200001234",
    )
    catalog = SourceCatalog(sources=[src_obj])
    cat_schema = json.loads(
        (REPO_ROOT / "specs" / "schemas" / "catalog.schema.json").read_text(encoding="utf-8")
    )
    jsonschema.Draft202012Validator(cat_schema).validate(
        catalog.model_dump(mode="json", by_alias=True)
    )

    # Advisory citation integrity: author/ROR concentration + self-citations + reciprocal ring
    dom_auth = CslAuthor.model_validate(
        {
            "family": "Alpha",
            "given": "A.",
            "orcid": "https://orcid.org/0000-0001-1111-1111",
            "ror": "https://ror.org/014weej12",
            "rors": ["https://ror.org/014weej12"],
        }
    )
    other_auth = CslAuthor.model_validate(
        {
            "family": "Beta",
            "given": "B.",
            "orcid": "https://orcid.org/0000-0002-2222-2222",
            "ror": "https://ror.org/059636586",
            "rors": ["https://ror.org/059636586"],
        }
    )
    corpus = [
        _make_source("src-ci01", "Alpha2023a", authors=[dom_auth]),
        _make_source("src-ci02", "Alpha2024b", authors=[dom_auth]),
        _make_source("src-ci03", "Alpha2025c", authors=[dom_auth]),
        _make_source("src-ci04", "Beta2025", authors=[other_auth]),
    ]
    ref_graph = {
        "src-ci02": ["src-ci01"],
        "src-ci03": ["src-ci01", "src-ci02"],
        "src-ci01": ["src-ci02"],  # reciprocal with src-ci02!
    }
    report = analyze_citation_integrity(corpus, reference_graph=ref_graph)
    assert report["advisory_only"] is True
    assert report["orcid_coverage"] == 1.0
    assert report["ror_coverage"] == 1.0
    codes = {adv["code"] for adv in report["advisories"]}
    assert "AUTHOR_CONCENTRATION_ADVISORY" in codes
    assert "INSTITUTION_ROR_CONCENTRATION_ADVISORY" in codes
    assert "HIGH_SELF_CITATION_RATE_ADVISORY" in codes
    assert "RECIPROCAL_CITATION_ADVISORY" in codes
    assert report["reciprocal_citations"] == [["src-ci01", "src-ci02"]]


# ---------------------------------------------------------------------------
# 4. Unbiased Active-Learning Prevalence & --random-sample K Parity
# ---------------------------------------------------------------------------


def test_unbiased_prevalence_vs_naive_bias_and_capture_recapture() -> None:
    # True pool: N=1000, R=50 (true prevalence = 5.0%).
    # Active learning screens top 100 finding 40 relevant -> naive = 40% (R_naive=400, 8x bias!).
    # Random calibration sample draws 90 from remaining 900 (pi = 0.10) and finds 1 relevant.
    ht_obs: list[tuple[int, float]] = (
        [(1, 1.0)] * 40 + [(0, 1.0)] * 60 + [(1, 0.10)] * 1 + [(0, 0.10)] * 89
    )
    est = estimate_unbiased_prevalence(
        total_pool_size=1000,
        random_sample_size=90,
        random_sample_included=1,
        ht_observations=ht_obs,
        al_screened_count=100,
        al_included_count=40,
    )
    assert est["calibrated"] is True
    assert est["primary_method"] == "horvitz_thompson"
    assert est["prevalence"] == pytest.approx(0.05, abs=1e-6)
    assert est["estimated_total_relevant"] == 50
    assert est["wilson_ci95"][0] <= 0.05 <= est["wilson_ci95"][1]
    assert est["naive_comparison"]["naive_estimated_total_relevant"] == 400
    assert est["naive_comparison"]["naive_upward_bias_factor"] == pytest.approx(8.0, rel=1e-3)

    # Edge case: 0 positives in random stratum -> still yields non-degenerate Wilson upper bound!
    ht_zero_rand = [(1, 1.0)] * 40 + [(0, 1.0)] * 60 + [(0, 0.10)] * 90
    est_zero = estimate_unbiased_prevalence(total_pool_size=1000, ht_observations=ht_zero_rand)
    assert est_zero["estimated_total_relevant"] == 40
    assert est_zero["wilson_ci95"][0] == pytest.approx(0.04, abs=1e-6)
    assert est_zero["wilson_ci95"][1] > 0.06  # positive Wilson upper bound despite 0/90

    # Pure SRS calibration sample
    srs_est = estimate_unbiased_prevalence(
        total_pool_size=500, random_sample_size=100, random_sample_included=6
    )
    w_ref = wilson_ci(6, 100)
    assert srs_est["primary_method"] == "random_calibration_sample"
    assert srs_est["prevalence"] == pytest.approx(0.06, abs=1e-6)
    assert srs_est["wilson_ci95"] == [round(w_ref.low, 6), round(w_ref.high, 6)]

    # Capture-Recapture Chapman-Lincoln-Petersen & Chao (true R=50, n1=40, n2=30, m2=24 -> 49.84)
    cap_est = estimate_unbiased_prevalence(
        total_pool_size=1000, capture_n1=40, capture_n2=30, capture_m2=24
    )
    assert cap_est["primary_method"] == "capture_recapture_chapman"
    expected_chapman = (41 * 31) / 25 - 1.0
    assert cap_est["capture_recapture"]["chapman_estimated_total_relevant"] == pytest.approx(
        expected_chapman, abs=1e-4
    )
    assert cap_est["capture_recapture"]["chao_lower_bound_relevant"] >= 46.0
    assert cap_est["estimated_total_relevant"] == math.ceil(expected_chapman)

    # Stopping telemetry annotates naive bias warning + carries unbiased_prevalence when supplied
    tel = compute_stopping_telemetry(
        finalized_outcomes=[1] * 40 + [0] * 60,
        total_pool_size=1000,
        ht_observations=ht_obs,
    )
    assert tel["prevalence_estimate"]["naive_bias_warning"] is True
    assert tel["unbiased_prevalence"]["estimated_total_relevant"] == 50


def test_cli_random_sample_slot_parity_and_stats_unbiased_prevalence(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ws = Workspace.init_workspace(
        tmp_path / "ws-rand-cal", pack_id="literature-review", locale="en", title="Calib Study"
    )
    sources = [_make_source(f"src-cal-{i:03d}", f"Cal{i:03d}2025") for i in range(20)]
    ws.save_catalog(SourceCatalog(sources=sources))
    init_rubric(ws, _demo_rubric())

    # Slot A draws random calibration sample K=5 via CLI
    code_a, env_a = _run_cli_json(
        capsys,
        [
            "screen",
            "prepare",
            "--stage",
            "title_abstract",
            "--slot",
            "a",
            "--random-sample",
            "5",
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert code_a == int(ExitCode.OK), env_a
    rs_a = env_a["data"]["random_sample"]
    assert rs_a["enabled"] is True
    assert rs_a["drawn_k"] == 5
    assert rs_a["inclusion_probability"] == pytest.approx(5 / 20, abs=1e-6)

    # Commit Slot A BEFORE Slot B prepares -> verify 0% cross-slot drift!
    sids = env_a["data"]["source_ids"]
    votes = [
        {"source_id": sid, "decision": "include"}
        if idx == 0
        else {
            "source_id": sid,
            "decision": "exclude",
            "exclusion_reason": "wrong_population_sample",
        }
        for idx, sid in enumerate(sids)
    ]
    record_screening(
        ws,
        {
            "batch_id": env_a["data"]["batch_id"],
            "slot": "a",
            "batch_sha256": env_a["data"]["batch_sha256"],
            "screener_id": "human-a",
            "screener_kind": "human",
            "votes": votes,
        },
    )

    code_b, env_b = _run_cli_json(
        capsys,
        [
            "screen",
            "prepare",
            "--stage",
            "title_abstract",
            "--slot",
            "b",
            "--random-sample",
            "5",
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert code_b == int(ExitCode.OK), env_b
    assert env_b["data"]["batch_id"] == env_a["data"]["batch_id"]
    assert env_b["data"]["source_ids"] == env_a["data"]["source_ids"]

    record_screening(
        ws,
        {
            "batch_id": env_b["data"]["batch_id"],
            "slot": "b",
            "batch_sha256": env_b["data"]["batch_sha256"],
            "screener_id": "human-b",
            "screener_kind": "human",
            "votes": votes,
        },
    )

    # `ri screen stats --json` automatically populates unbiased_prevalence from calibration!
    stats = screening_stats(ws, stage="title_abstract")
    unbiased = stats["stopping_telemetry"]["title_abstract"]["unbiased_prevalence"]
    assert unbiased is not None
    assert unbiased["calibrated"] is True
    assert unbiased["prevalence"] == pytest.approx(1 / 5, abs=1e-6)
    assert unbiased["estimated_total_relevant"] == 4  # 0.20 * 20


# ---------------------------------------------------------------------------
# 5. AI-vs-Human RAISE Validation Metrics & RAISE 2025/2026 Transparency Export
# ---------------------------------------------------------------------------


def test_ai_vs_human_validation_metrics_and_raise_2025_disclosure(tmp_path: Path) -> None:
    ws = Workspace.init_workspace(
        tmp_path / "ws-raise",
        pack_id="literature-review",
        locale="en",
        title="RAISE 2025/2026 Validation Review",
    )
    sources = [_make_source(f"src-r{i:03d}", f"Raise{i:02d}2025") for i in range(10)]
    ws.save_catalog(SourceCatalog(sources=sources))
    init_rubric(ws, _demo_rubric())

    prep_a = prepare_screening(ws, stage="title_abstract", slot="a")
    prep_b = prepare_screening(ws, stage="title_abstract", slot="b")
    sids = prep_a["source_ids"]

    # Hybrid AI (Slot A: llm_model) vs Human (Slot B: human) + human resolution on conflicts:
    # Truth across 10 sources: s0..s3 = include (4), s4..s9 = exclude (6)
    # Slot A AI predictions:
    #   s0, s1, s2 -> include (3 TP)
    #   s3         -> exclude (1 FN -> false exclusion!)
    #   s4         -> include (1 FP)
    #   s5..s9     -> exclude (5 TN)
    ai_votes = []
    human_votes = []
    for idx, sid in enumerate(sids):
        ai_dec = "include" if idx in (0, 1, 2, 4) else "exclude"
        hu_dec = "include" if idx in (0, 1, 2, 3) else "exclude"
        v_ai: dict[str, Any] = {"source_id": sid, "decision": ai_dec}
        if ai_dec == "exclude":
            v_ai["exclusion_reason"] = "wrong_population_sample"
        ai_votes.append(v_ai)

        v_hu: dict[str, Any] = {"source_id": sid, "decision": hu_dec}
        if hu_dec == "exclude":
            v_hu["exclusion_reason"] = "wrong_population_sample"
        human_votes.append(v_hu)

    record_screening(
        ws,
        {
            "batch_id": prep_a["batch_id"],
            "slot": "a",
            "batch_sha256": prep_a["batch_sha256"],
            "screener_id": "prisma-screener-a",
            "screener_kind": "llm_model",
            "model_id": "claude-haiku-4-5",
            "host_platform": "claude_code",
            "votes": ai_votes,
        },
    )
    record_screening(
        ws,
        {
            "batch_id": prep_b["batch_id"],
            "slot": "b",
            "batch_sha256": prep_b["batch_sha256"],
            "screener_id": "lead-human-b",
            "screener_kind": "human",
            "votes": human_votes,
        },
    )
    # Resolve the 2 conflicts (s3 -> include, s4 -> exclude) via mandatory human tie-break
    resolve_screening(
        ws,
        {
            "resolutions": [
                {
                    "source_id": sids[3],
                    "stage": "title_abstract",
                    "final_decision": "include",
                    "resolver_kind": "human",
                    "resolver_id": "pi-reviewer",
                    "rationale": "Eligible adult ICU sepsis cohort confirmed.",
                },
                {
                    "source_id": sids[4],
                    "stage": "title_abstract",
                    "final_decision": "exclude",
                    "exclusion_reason": "wrong_population_sample",
                    "resolver_kind": "human",
                    "resolver_id": "pi-reviewer",
                    "rationale": "Pediatric non-ICU sample excluded.",
                },
            ]
        },
    )

    stats = screening_stats(ws, stage="title_abstract")
    ai_val = stats["stages"]["title_abstract"]["ai_validation"]
    assert ai_val == stats["ai_validation"]["title_abstract"]
    assert ai_val["available"] is True
    assert ai_val["n_validated"] == 10
    assert ai_val["confusion_matrix"] == {"tp": 3, "fp": 1, "tn": 5, "fn": 1}

    w_sens = wilson_ci(3, 4)
    w_spec = wilson_ci(5, 6)
    w_npv = wilson_ci(5, 6)
    w_fer = wilson_ci(1, 4)
    assert ai_val["sensitivity"] == pytest.approx(0.75, abs=1e-6)
    assert ai_val["sensitivity_ci95"] == [round(w_sens.low, 6), round(w_sens.high, 6)]
    assert ai_val["specificity"] == pytest.approx(5 / 6, abs=1e-6)
    assert ai_val["specificity_ci95"] == [round(w_spec.low, 6), round(w_spec.high, 6)]
    assert ai_val["npv"] == pytest.approx(5 / 6, abs=1e-6)
    assert ai_val["npv_ci95"] == [round(w_npv.low, 6), round(w_npv.high, 6)]
    assert ai_val["false_exclusion_rate"] == pytest.approx(0.25, abs=1e-6)
    assert ai_val["false_exclusion_rate_ci95"] == [round(w_fer.low, 6), round(w_fer.high, 6)]
    assert "a" in ai_val["by_slot"] and "b" not in ai_val["by_slot"]
    assert any(w["code"] == "AI_SCREENING_SENSITIVITY_BELOW_THRESHOLD" for w in stats["warnings"])

    # Add an INSPECT-SR appraisal & a verified deterministic event for rich RAISE 1-3 report
    seeded = seed_inspect_sr_checks(ws, sids[0])
    record_appraisal(ws, seeded["payload"], tool="inspect_sr")
    record_event(
        ws,
        activity_type="source_verify",
        tool_name="ri verify catalog",
        human_verified=True,
        summary_note="Verified all 10 sources.",
    )

    chain = verify_provenance_chain(ws)
    assert chain["ok"] is True
    assert chain["head_sha256"] is not None

    # Export RAISE 2025/2026 disclosure (EN)
    md_en = export_ai_disclosure(ws, fmt="raise-2025")
    assert "# RAISE 2025/2026 AI Transparency & Governance Report" in md_en
    assert "## RAISE 1 — Stage-by-Stage AI & Human Role Allocation" in md_en
    assert "## RAISE 2 — Empirical Validation & Oversight Metrics Summary" in md_en
    assert "## RAISE 3 — Accountability, Governance & Cryptographic Integrity Safeguards" in md_en
    assert chain["head_sha256"] in md_en
    assert "claude-haiku-4-5" in md_en
    assert "0.750" in md_en  # Sensitivity
    assert "0.833" in md_en  # Specificity / NPV
    assert "0.250" in md_en  # False Exclusion Rate
    assert "`inspect_sr`=1" in md_en

    # Switch workspace locale to TR and verify Turkish RAISE 2025/2026 rendering
    cfg = ws.load_config()
    cfg.locale = "tr"
    ws.save_config(cfg)
    md_tr = export_ai_disclosure(ws, fmt="raise-2025")
    assert "# RAISE 2025/2026 Yapay Zekâ Şeffaflık ve Yönetişim Raporu" in md_tr
    assert "## RAISE 1 — Aşama Bazlı Yapay Zekâ ve İnsan Rol Dağılımı" in md_tr
    assert "## RAISE 2 — Ampirik Doğrulama ve Gözetim Metrikleri Özeti" in md_tr
    assert (
        "## RAISE 3 — Hesap Verebilirlik, Yönetişim ve Kriptografik Bütünlük Güvenceleri"
        in md_tr
    )
    assert chain["head_sha256"] in md_tr

    # Tampering provenance ledger surfaces CRITICAL warning in RAISE 2025/2026 report
    raw_prov = ws.provenance_path.read_text(encoding="utf-8")
    ws.provenance_path.write_text(
        raw_prov.replace("Verified all 10 sources.", "TAMPERED_NOTE"), encoding="utf-8"
    )
    md_tampered = export_ai_disclosure(ws, fmt="raise-2025")
    assert "BOZULMUŞ (COMPROMISED)" in md_tampered
    assert "KRİTİK UYARI" in md_tampered


def test_dual_ai_conservative_validation_hybrid_random_and_retracted_subject(
    tmp_path: Path,
) -> None:
    ws = Workspace.init_workspace(
        tmp_path / "ws-edge",
        pack_id="literature-review",
        locale="en",
        title="Dual-AI & Hybrid Calibration Edge Cases",
    )
    retracted_meta = _make_source(
        "src-meta001",
        "RetrMeta2024",
        tier=EvidenceTier.RETRACTED_BLOCKED,
        lifecycle="blocked_retracted",
        retraction_status="retracted",
        allow_retracted_as_subject=True,
    )
    normal_sources = [_make_source(f"src-edg{i:03d}", f"Edge{i:03d}2025") for i in range(12)]
    ws.save_catalog(SourceCatalog(sources=[retracted_meta, *normal_sources]))

    # Retracted source with allow_retracted_as_subject=True records INSPECT-SR with advisory
    seeded_meta = seed_inspect_sr_checks(ws, "src-meta001")
    rec_meta = record_appraisal(ws, seeded_meta["payload"], tool="inspect_sr")
    assert rec_meta["appraisal"]["overall_judgment"] == "serious_concerns"
    assert any("allow_retracted_as_subject=True" in a for a in rec_meta["advisories"])

    # Tool mismatch raises AppraisalError
    with pytest.raises(AppraisalError) as exc_mis:
        record_appraisal(ws, seeded_meta["payload"], tool="rob2")
    assert exc_mis.value.code == "APPRAISAL_TOOL_MISMATCH"

    # Hybrid --prioritize --batch-size 8 --random-sample 3 maintains exact Slot A<->B parity
    init_rubric(ws, _demo_rubric())
    prep_a = prepare_screening(
        ws,
        stage="title_abstract",
        slot="a",
        batch_size=8,
        prioritize=True,
        random_sample=3,
    )
    prep_b = prepare_screening(
        ws,
        stage="title_abstract",
        slot="b",
        batch_size=8,
        prioritize=True,
        random_sample=3,
    )
    assert prep_a["batch_id"] == prep_b["batch_id"]
    assert prep_a["source_ids"] == prep_b["source_ids"]
    assert len(prep_a["source_ids"]) == 8
    assert prep_a["random_sample"]["drawn_k"] == 3
    assert prep_a["prioritized"] is True

    # Dual-AI slots (both llm_model): conservative dual-AI excludes only when BOTH exclude
    sids = prep_a["source_ids"][:4]
    full_a = [
        {"source_id": sid, "decision": "include"}
        if idx in (0, 1)
        else {
            "source_id": sid,
            "decision": "exclude",
            "exclusion_reason": "wrong_population_sample",
        }
        for idx, sid in enumerate(prep_a["source_ids"])
    ]
    full_b = [
        {"source_id": sid, "decision": "include"}
        if idx in (0, 2)
        else {
            "source_id": sid,
            "decision": "exclude",
            "exclusion_reason": "wrong_population_sample",
        }
        for idx, sid in enumerate(prep_a["source_ids"])
    ]
    record_screening(
        ws,
        {
            "batch_id": prep_a["batch_id"],
            "slot": "a",
            "batch_sha256": prep_a["batch_sha256"],
            "screener_id": "ai-slot-a",
            "screener_kind": "llm_model",
            "model_id": "haiku-a",
            "votes": full_a,
        },
    )
    record_screening(
        ws,
        {
            "batch_id": prep_b["batch_id"],
            "slot": "b",
            "batch_sha256": prep_b["batch_sha256"],
            "screener_id": "ai-slot-b",
            "screener_kind": "llm_model",
            "model_id": "flash-b",
            "votes": full_b,
        },
    )
    # Human adjudicates sids[0..3]:
    # s0: A=inc, B=inc -> comb=inc, human=inc (TP)
    # s1: A=inc, B=exc -> comb=inc, human=exc (FP)
    # s2: A=exc, B=inc -> comb=inc, human=inc (TP)
    # s3: A=exc, B=exc -> comb=exc, human=exc (TN)
    resolve_screening(
        ws,
        {
            "resolutions": [
                {
                    "source_id": sids[0],
                    "stage": "title_abstract",
                    "final_decision": "include",
                    "resolver_kind": "human",
                    "resolver_id": "pi",
                    "rationale": "Confirmed include.",
                },
                {
                    "source_id": sids[1],
                    "stage": "title_abstract",
                    "final_decision": "exclude",
                    "exclusion_reason": "wrong_population_sample",
                    "resolver_kind": "human",
                    "resolver_id": "pi",
                    "rationale": "Confirmed exclude.",
                },
                {
                    "source_id": sids[2],
                    "stage": "title_abstract",
                    "final_decision": "include",
                    "resolver_kind": "human",
                    "resolver_id": "pi",
                    "rationale": "Confirmed include.",
                },
                {
                    "source_id": sids[3],
                    "stage": "title_abstract",
                    "final_decision": "exclude",
                    "exclusion_reason": "wrong_population_sample",
                    "resolver_kind": "human",
                    "resolver_id": "pi",
                    "rationale": "Verified agreed exclude.",
                },
            ]
        },
    )
    st = screening_stats(ws, stage="title_abstract")
    ai_v = st["ai_validation"]["title_abstract"]
    assert ai_v["available"] is True
    assert ai_v["n_validated"] == 4
    assert ai_v["confusion_matrix"] == {"tp": 2, "fp": 1, "tn": 1, "fn": 0}
    assert ai_v["sensitivity"] == 1.0
    assert ai_v["false_exclusion_rate"] == 0.0
    assert ai_v["npv"] == 1.0
    assert set(ai_v["by_slot"].keys()) == {"a", "b"}
    assert ai_v["models"] == ["flash-b", "haiku-a"]

