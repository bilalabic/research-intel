"""Comprehensive Phase 2A tests for 4 new Declarative Domain Packs and generic validators."""

from __future__ import annotations

import json
import re
import shutil
from pathlib import Path
from typing import Any

import pytest

from research_intel.adapters.ci_gates import (
    ALLOWED_FRONTMATTER_KEYS,
    SKILL_MAX_BYTES,
    SKILL_MAX_LINES,
    check_ci_g3_frontmatter_and_macros,
    check_ci_g4_flat_structure_and_naming,
    check_ci_g5_size_budgets,
    parse_frontmatter,
)
from research_intel.cli.app import main as cli_main
from research_intel.core.io_utils import write_text_utf8
from research_intel.core.workspace import Workspace
from research_intel.packs.registry import (
    get_pack,
    list_packs,
    pack_root,
    validate_pack_manifest,
)
from research_intel.packs.runner import validate_active_pack
from research_intel.schemas import (
    CliEnvelope,
    CslAuthor,
    CslIssued,
    CslItem,
    EvidenceTier,
    ExitCode,
    SourceCatalog,
    SourceIdentifiers,
    SourceRecord,
    SourceVerification,
    VerificationStatus,
    WorkspaceConfig,
)

ALL_FIVE_PACKS: tuple[str, ...] = (
    "tubitak-2209a",
    "literature-review",
    "journal-article",
    "thesis",
    "grant-proposal",
)

NEW_FOUR_PACKS: tuple[str, ...] = (
    "literature-review",
    "journal-article",
    "thesis",
    "grant-proposal",
)


def _run_cli_json(
    capsys: pytest.CaptureFixture[str], argv: list[str]
) -> tuple[int, dict[str, Any]]:
    code = cli_main(argv)
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    CliEnvelope.model_validate(payload)
    return code, payload


def _page_2021_catalog() -> SourceCatalog:
    rec = SourceRecord(
        source_id="src-page-2021",
        citekey="Page2021",
        csl=CslItem(
            id="Page2021",
            type="article-journal",
            title=(
                "The PRISMA 2020 statement: an updated guideline "
                "for reporting systematic reviews"
            ),
            author=[CslAuthor(family="Page", given="Matthew J.")],
            issued=CslIssued(date_parts=[[2021]]),
            container_title="BMJ",
            volume=372,
            page="n71",
            DOI="10.1136/bmj.n71",
        ),
        identifiers=SourceIdentifiers(doi="10.1136/bmj.n71"),
        evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
        lifecycle_status="verified",
        verification=SourceVerification(
            status=VerificationStatus.VERIFIED,
            retraction_status="clean",
            vor_status="vor",
            sources_consulted=["crossref"],
        ),
    )
    return SourceCatalog(sources=[rec])


def _words(n: int, *, seed: str = "evidence") -> str:
    vocab = [
        seed,
        "analysis",
        "method",
        "sample",
        "protocol",
        "finding",
        "review",
        "rigor",
        "metric",
        "scope",
    ]
    return " ".join(vocab[i % len(vocab)] for i in range(n))


# ---------------------------------------------------------------------------
# 1. Discovery, Manifest Schema, Exact SHA-256 Hashes & Tamper Detection
# ---------------------------------------------------------------------------


def test_cli_pack_list_discovers_all_five_packs(
    capsys: pytest.CaptureFixture[str],
) -> None:
    code, payload = _run_cli_json(capsys, ["pack", "list", "--json"])
    assert code == int(ExitCode.OK)
    assert payload["ok"] is True
    assert payload["data"]["count"] == 5

    found_ids = {p["pack_id"] for p in payload["data"]["packs"]}
    assert found_ids == set(ALL_FIVE_PACKS)

    manifests = {m.pack_id: m for m in list_packs()}
    assert set(manifests.keys()) == set(ALL_FIVE_PACKS)


@pytest.mark.parametrize("pack_id", ALL_FIVE_PACKS)
def test_cli_pack_validate_require_skills_passes_all_five_packs(
    pack_id: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    code, payload = _run_cli_json(
        capsys, ["pack", "validate", pack_id, "--require-skills", "--json"]
    )
    assert code == int(ExitCode.OK), payload
    assert payload["ok"] is True, payload["errors"]
    assert payload["errors"] == []
    assert payload["warnings"] == []
    checks = payload["data"]["checks"]
    assert checks["manifest"]["ok"] is True
    assert checks["default_rules"]["ok"] is True
    assert all(v["ok"] for v in checks["rules_catalog"].values())
    assert all(v["ok"] for v in checks["templates"].values())
    assert all(v["ok"] for v in checks["rubrics"].values())
    assert all(v["ok"] for v in checks["validators"].values())
    assert all(v["ok"] for v in checks["skills"].values())


def test_new_pack_workflow_stages_locales_and_disclosure_contracts() -> None:
    expected: dict[str, dict[str, Any]] = {
        "literature-review": {
            "mode": "cyclic",
            "stages": ["protocol", "search", "screen", "extract", "synthesize", "audit"],
            "disclosure": "generic",
            "skill": "literature-review-run-prisma",
        },
        "journal-article": {
            "mode": "cyclic",
            "stages": ["scoping", "draft", "audit", "submit", "revise-and-resubmit"],
            "disclosure": "ieee",
            "skill": "journal-article-prepare-manuscript",
        },
        "thesis": {
            "mode": "linear",
            "stages": [
                "proposal",
                "literature",
                "methodology",
                "findings",
                "writing",
                "defense-ready",
            ],
            "disclosure": "generic",
            "skill": "thesis-prepare-dissertation",
        },
        "grant-proposal": {
            "mode": "linear",
            "stages": [
                "concept",
                "literature",
                "methodology",
                "budget-timeline",
                "review",
                "submission-ready",
            ],
            "disclosure": "generic",
            "skill": "grant-proposal-prepare-application",
        },
    }
    for pack_id, spec in expected.items():
        manifest = get_pack(pack_id)
        assert manifest.supported_locales == ["tr", "en"]
        assert manifest.workflow_stages is not None
        assert manifest.workflow_stages.mode == spec["mode"]
        assert [s.id for s in manifest.workflow_stages.stages] == spec["stages"]
        assert manifest.disclosure_policy is not None
        assert manifest.disclosure_policy.default_format == spec["disclosure"]
        assert [s.materialized_name for s in manifest.skills] == [spec["skill"]]


@pytest.mark.parametrize("pack_id", NEW_FOUR_PACKS)
def test_pack_manifest_detects_tampered_rules_hash(pack_id: str, tmp_path: Path) -> None:
    src = pack_root(pack_id)
    dst_packs = tmp_path / "packs"
    dst = dst_packs / pack_id
    shutil.copytree(src, dst)

    manifest = get_pack(pack_id, packs_dir=dst_packs)
    rules_path = dst / manifest.default_rules
    rules_path.write_bytes(rules_path.read_bytes() + b"\n")

    report = validate_pack_manifest(pack_id, packs_dir=dst_packs, require_skills=True)
    assert report["ok"] is False
    assert any("SHA-256 mismatch" in err for err in report["errors"])


# ---------------------------------------------------------------------------
# 2. Strict 5-Field Frontmatter, Size Budget, Macro & Pure-LF Hygiene
# ---------------------------------------------------------------------------


def test_new_pack_skills_strict_frontmatter_size_and_encoding_hygiene() -> None:
    skill_roots = [pack_root(pid) / "skills" for pid in NEW_FOUR_PACKS]

    g3 = check_ci_g3_frontmatter_and_macros(skill_roots)
    assert g3.passed is True, g3.violations
    assert g3.details["checked_skills"] == 4

    g5 = check_ci_g5_size_budgets(None, skill_roots)
    assert g5.passed is True, g5.violations
    assert g5.details["skills_checked"] == 4

    for pid in NEW_FOUR_PACKS:
        p_root = pack_root(pid)
        g4 = check_ci_g4_flat_structure_and_naming(p_root / "skills")
        assert g4.passed is True, f"{pid}: {g4.violations}"

        for sk_dir in sorted((p_root / "skills").iterdir()):
            skill_md = sk_dir / "SKILL.md"
            raw = skill_md.read_bytes()
            text = raw.decode("utf-8")
            assert len(text.splitlines()) <= SKILL_MAX_LINES
            assert len(raw) <= SKILL_MAX_BYTES
            meta, _body, err = parse_frontmatter(text)
            assert err is None and meta is not None
            assert set(meta.keys()) <= ALLOWED_FRONTMATTER_KEYS
            assert "allowed-tools" not in meta
            assert "context" not in meta
            assert meta["name"] == sk_dir.name

        # Pure LF, UTF-8 no BOM, 0 symlinks across all pack files
        for path in p_root.rglob("*"):
            assert not path.is_symlink(), f"Symlink forbidden: {path}"
            if path.is_file():
                raw = path.read_bytes()
                assert not raw.startswith(b"\xef\xbb\xbf"), f"BOM found in {path}"
                assert b"\r" not in raw, f"CR/CRLF found in {path}"


# ---------------------------------------------------------------------------
# 3. Pack 1: literature-review (PRISMA 2020) Positive & Negative Tests
# ---------------------------------------------------------------------------


def _make_valid_prisma_review_md(
    *,
    screened: int = 80,
    included: int = 12,
    include_rob: bool = True,
    ref_line: str = (
        "1. Page, M. J. (2021). The PRISMA 2020 statement: an updated guideline for "
        "reporting systematic reviews. BMJ, 372, n71. https://doi.org/10.1136/bmj.n71"
    ),
    extra_text: str = "",
) -> str:
    rob_sentence = (
        "Risk of bias and quality appraisal were evaluated independently using the JBI checklist."
        if include_rob
        else "Studies were summarized narratively without formal scoring."
    )
    return (
        "# Systematic Review of Evidence Verification Workflows\n\n"
        f"## Structured Abstract\n{_words(75, seed='systematic')}.\n\n"
        "## 1. Introduction\n"
        "Evidence verification across academic research workflows remains inconsistent and "
        "prone to citation errors (Page, 2021). This systematic review evaluates deterministic "
        "verification pipelines and their effect on reproducibility across empirical studies.\n\n"
        "## 2. Methods\n"
        "We applied explicit inclusion and exclusion eligibility criteria targeting peer-reviewed "
        "empirical evaluations published between 2015 and 2026. Searches were executed across "
        "Crossref, OpenAlex, and Europe PMC databases using reproducible Boolean search strings. "
        f"{rob_sentence}\n\n"
        "## 3. Results\n"
        "Database searches identified 100 records, yielding 12 included studies after two-stage "
        "screening and full-text eligibility assessment (Page, 2021).\n\n"
        "| PRISMA 2020 Stage | Count |\n"
        "| :--- | ---: |\n"
        "| Records identified from databases | 100 |\n"
        "| Duplicates removed before screening | 20 |\n"
        f"| Records screened (title and abstract) | {screened} |\n"
        "| Records excluded at title/abstract screening | 55 |\n"
        "| Reports sought for retrieval | 25 |\n"
        "| Reports not retrieved | 3 |\n"
        "| Reports assessed for eligibility (full text) | 22 |\n"
        "| Reports excluded after full-text assessment | 10 |\n"
        f"| Studies included in review | {included} |\n\n"
        "## 4. Discussion\n"
        "Deterministic verification pipelines consistently reduce attribution errors across "
        "disciplines, though heterogeneity in study designs and limited full-text availability "
        f"bound generalizability. {extra_text}\n\n"
        f"## References\n{ref_line}\n"
    )


def test_literature_review_init_positive_and_negative(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ws_dir = tmp_path / "lr-en"
    code, init_res = _run_cli_json(
        capsys,
        [
            "init",
            str(ws_dir),
            "--pack",
            "literature-review",
            "--locale",
            "en",
            "--title",
            "Systematic Review of Verification",
            "--json",
        ],
    )
    assert code == int(ExitCode.OK), init_res

    ws = Workspace.open(ws_dir)
    ws.save_catalog(_page_2021_catalog())
    cfg = ws.load_config()
    cfg.pack_config["prisma"] = {
        "records_identified": 100,
        "duplicates_removed": 20,
        "records_screened": 80,
        "records_excluded_title_abstract": 55,
        "reports_sought": 25,
        "reports_not_retrieved": 3,
        "reports_assessed": 22,
        "reports_excluded_fulltext": 10,
        "studies_included": 12,
        "exclusion_reasons": {"wrong_design": 6, "insufficient_data": 4},
    }
    ws.save_config(cfg)
    write_text_utf8(
        ws.outputs_dir / "drafts" / "systematic-review.md",
        _make_valid_prisma_review_md(),
    )

    # Positive: runner + strict audit stage + CLI pack check
    rep = validate_active_pack(ws, stage="audit", strict=True)
    assert rep["ok"] is True, rep["errors"]
    assert rep["pack_id"] == "literature-review"

    code, chk = _run_cli_json(capsys, ["pack", "check", "--workspace", str(ws_dir), "--json"])
    assert code == int(ExitCode.OK), chk
    assert chk["ok"] is True

    # Positive: protocol stage
    protocol_md = (
        "## 1. Research Questions\n"
        "This systematic review investigates how deterministic citation verification impacts "
        "hallucination rates across empirical research syntheses.\n\n"
        "## 2. Eligibility Criteria\n"
        "Inclusion criteria cover peer-reviewed empirical evaluations; exclusion criteria "
        "exclude unverified preprints, editorials, and retracted publications.\n\n"
        "## 3. Search Strategy\n"
        "We query Crossref, OpenAlex, and Europe PMC databases using reproducible Boolean "
        "search strings and forward/backward snowballing.\n\n"
        "## 4. Screening and Data Extraction\n"
        "Two reviewers screen titles, abstracts, and full texts independently, extracting "
        "sample size, design, outcomes, and evidence tiers.\n"
    )
    write_text_utf8(ws.outputs_dir / "drafts" / "review-protocol.md", protocol_md)
    proto_rep = validate_active_pack(ws, stage="protocol", strict=True)
    assert proto_rep["ok"] is True, proto_rep["errors"]

    # Negative 1: PRISMA arithmetic mismatch + missing RoB + placeholder + missing DOI
    bad_no_doi = (
        "1. Page, M. J. (2021). The PRISMA 2020 statement: an updated guideline for "
        "reporting systematic reviews. BMJ, 372, n71."
    )
    write_text_utf8(
        ws.outputs_dir / "drafts" / "systematic-review.md",
        _make_valid_prisma_review_md(
            screened=85,
            included=14,
            include_rob=False,
            ref_line=bad_no_doi,
            extra_text="More results TODO.",
        ),
    )
    cfg.pack_config["prisma"]["exclusion_reasons"] = {"wrong_design": 3}
    ws.save_config(cfg)

    bad_rep = validate_active_pack(ws, stage="audit")
    assert bad_rep["ok"] is False
    joined = "\n".join(bad_rep["errors"])
    assert "screening mismatch" in joined
    assert "inclusion mismatch" in joined
    assert "exclusion reasons sum" in joined
    assert "risk_of_bias" in joined
    assert "Unresolved placeholder" in joined
    assert "missing DOI" in joined


# ---------------------------------------------------------------------------
# 4. Pack 2: journal-article (IMRaD + APA7 / IEEE / Vancouver) Tests
# ---------------------------------------------------------------------------


def _make_valid_imrad_md(
    *,
    cite_token: str = "[1]",
    ref_line: str = (
        "[1] M. J. Page, 'The PRISMA 2020 statement: an updated guideline for reporting "
        "systematic reviews,' BMJ, vol. 372, p. n71, 2021. https://doi.org/10.1136/bmj.n71"
    ),
    abstract_words: int = 90,
    include_ethics: bool = True,
    include_data_avail: bool = True,
    include_ai: bool = True,
) -> str:
    decls: list[str] = []
    if include_ethics:
        decls.append(
            "- **Ethics Statement:** Institutional ethics board exemption #2026-041 was granted."
        )
    if include_data_avail:
        decls.append(
            "- **Data Availability:** Anonymized datasets and scripts are archived at Zenodo."
        )
    if include_ai:
        decls.append(
            "- **AI Disclosure:** Generative AI was used solely for language editing "
            "under author review."
        )
    decl_block = "\n".join(decls) or "No declarations provided."
    return (
        "# Deterministic Evidence Auditing for Empirical Manuscripts\n\n"
        f"## Abstract\n{_words(abstract_words, seed='manuscript')}.\n\n"
        "**Keywords:** verification, reproducibility, systematic auditing, academic integrity\n\n"
        "## 1. Introduction\n"
        f"Modern publishing demands transparent verification of cited evidence {cite_token}. "
        "Prior manual reviews suffer from high error rates when checking reference provenance, "
        "statistical consistency, and methodological reporting obligations.\n\n"
        "## 2. Methods\n"
        "We conducted a controlled benchmark across 120 open-access articles using deterministic "
        "schema validation, DOI reconciliation, and Wilson confidence interval estimation "
        f"following transparent reporting standards {cite_token}.\n\n"
        "## 3. Results\n"
        "Automated pre-submission auditing detected 96.4% of missing DOIs and 100% of retracted "
        "references across the evaluation benchmark (95% CI [91.2%, 98.7%], n = 120), with zero "
        "false-positive blocks on valid catalog entries.\n\n"
        "## 4. Discussion\n"
        "Deterministic verification complements peer review by eliminating mechanical defects "
        "before editorial screening. Limitations include reliance on open bibliographic APIs "
        "and manual inspection for paywalled monographs without machine-readable full text.\n\n"
        f"## 5. Declarations\n{decl_block}\n\n"
        f"## References\n{ref_line}\n"
    )


def test_journal_article_profiles_positive_and_negative(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ws_dir = tmp_path / "ja-en"
    code, init_res = _run_cli_json(
        capsys,
        [
            "init",
            str(ws_dir),
            "--pack",
            "journal-article",
            "--locale",
            "en",
            "--title",
            "IMRaD Manuscript Study",
            "--json",
        ],
    )
    assert code == int(ExitCode.OK), init_res

    ws = Workspace.open(ws_dir)
    ws.save_catalog(_page_2021_catalog())

    # 1. IEEE profile positive
    cfg = ws.load_config()
    cfg.pack_config["style_profile"] = "ieee"
    ws.save_config(cfg)
    write_text_utf8(ws.outputs_dir / "drafts" / "imrad-manuscript.md", _make_valid_imrad_md())
    assert validate_active_pack(ws, stage="submit", strict=True)["ok"] is True

    # 2. APA7 profile positive
    cfg.pack_config["style_profile"] = "apa7"
    ws.save_config(cfg)
    apa_ref = (
        "Page, M. J. (2021). The PRISMA 2020 statement: an updated guideline for reporting "
        "systematic reviews. BMJ, 372, n71. https://doi.org/10.1136/bmj.n71"
    )
    write_text_utf8(
        ws.outputs_dir / "drafts" / "imrad-manuscript.md",
        _make_valid_imrad_md(cite_token="(Page, 2021)", ref_line=apa_ref),
    )
    assert validate_active_pack(ws, stage="audit", strict=True)["ok"] is True

    # 3. Vancouver profile positive (allows up to 300 abstract words & (1) numeric cites)
    cfg.pack_config["style_profile"] = "vancouver"
    ws.save_config(cfg)
    van_ref = (
        "1. Page MJ. The PRISMA 2020 statement: an updated guideline for reporting "
        "systematic reviews. BMJ. 2021;372:n71. https://doi.org/10.1136/bmj.n71"
    )
    write_text_utf8(
        ws.outputs_dir / "drafts" / "imrad-manuscript.md",
        _make_valid_imrad_md(cite_token="(1)", ref_line=van_ref, abstract_words=275),
    )
    assert validate_active_pack(ws, stage="submit", strict=True)["ok"] is True

    # 4. Revise-and-resubmit positive & negative
    rr_missing = validate_active_pack(ws, stage="revise-and-resubmit")
    assert rr_missing["ok"] is False
    assert any("Response-to-reviewers" in e for e in rr_missing["errors"])

    write_text_utf8(
        ws.outputs_dir / "drafts" / "response-to-reviewers.md",
        "# Response to Reviewers\n\n## Reviewer 1\n- R1.1: Added CIs in Section 3.\n",
    )
    assert validate_active_pack(ws, stage="revise-and-resubmit", strict=True)["ok"] is True

    # 5. Negative tests: invalid profile, overlong abstract, missing ethics/data, dangling IEEE cite
    cfg.pack_config["style_profile"] = "chicago"
    ws.save_config(cfg)
    bad_prof = validate_active_pack(ws, stage="audit")
    assert bad_prof["ok"] is False
    assert any("Unsupported journal style_profile" in e for e in bad_prof["errors"])

    cfg.pack_config["style_profile"] = "ieee"
    ws.save_config(cfg)
    write_text_utf8(
        ws.outputs_dir / "drafts" / "imrad-manuscript.md",
        _make_valid_imrad_md(
            cite_token="[1, 9]",
            abstract_words=290,
            include_ethics=False,
            include_data_avail=False,
        ),
    )
    bad_ms = validate_active_pack(ws, stage="audit")
    assert bad_ms["ok"] is False
    joined = "\n".join(bad_ms["errors"])
    assert "exceeds word limit" in joined
    assert "Required journal disclosure missing: ethics" in joined
    assert "Required journal disclosure missing: data_availability" in joined
    assert "Numeric citation [9]" in joined


# ---------------------------------------------------------------------------
# 5. Pack 3: thesis (Bilingual TR+EN Abstract & Chapters) Tests
# ---------------------------------------------------------------------------


def _make_valid_thesis_md(
    *,
    include_en_abstract: bool = True,
    identical_abstracts: bool = False,
    include_ethics: bool = True,
    include_findings: bool = True,
) -> str:
    tr_abs = _words(65, seed="arastirma")
    en_abs = tr_abs if identical_abstracts else _words(65, seed="dissertation")
    en_section = (
        f"## Abstract\n{en_abs}.\n\n"
        "**Keywords:** evidence verification, reproducibility, "
        "academic integrity, thesis auditing\n\n"
        if include_en_abstract
        else ""
    )
    ethics_sec = (
        "## Declaration of Originality and Ethics\n"
        "This thesis was approved by the University Ethics Committee (Ref: 2026-88) "
        "and represents original scholarly work by the author.\n\n"
        if include_ethics
        else ""
    )
    findings_sec = (
        "## Chapter 4: Findings\n"
        "Empirical evaluation across 90 graduate manuscripts demonstrated substantial improvements "
        "in reference verification accuracy (kappa = 0.87, 95% CI [0.80, 0.94]) with full "
        "traceability from source spans to final thesis chapters.\n\n"
        if include_findings
        else ""
    )
    return (
        "# Reproducible Evidence Architecture for Graduate Dissertations\n\n"
        f"{ethics_sec}"
        f"## Özet\n{tr_abs}.\n\n"
        "**Anahtar Kelimeler:** kanıt doğrulama, tekrarlanabilirlik, "
        "akademik bütünlük, tez denetimi\n\n"
        f"{en_section}"
        "## Chapter 1: Introduction\n"
        "Graduate theses require rigorous synthesis of verified primary sources across "
        "bilingual academic ecosystems (Page, 2021). This dissertation establishes a "
        "deterministic architecture for maintaining verifiable claim-evidence links.\n\n"
        "## Chapter 2: Literature Review\n"
        "Prior reporting guidelines emphasize transparent selection, reproducible search strings, "
        "and explicit limitations (Page, 2021). However, institutional thesis workflows rarely "
        "enforce machine-checked verification prior to committee defense.\n\n"
        "## Chapter 3: Methodology\n"
        "We employ a mixed-methods empirical evaluation combining automated schema audits, "
        "inter-rater reliability analysis across independent reviewers, and controlled defect "
        "injection tests on anonymized thesis corpora.\n\n"
        f"{findings_sec}"
        "## Chapter 5: Discussion and Conclusion\n"
        "Integrating deterministic verification gates into graduate supervision reduces citation "
        "defects without restricting scholarly writing styles. Key limitations include manual "
        "handling of archival print monographs and institutional portal formatting rules.\n\n"
        "## References\n"
        "1. Page, M. J. (2021). The PRISMA 2020 statement: an updated guideline for reporting "
        "systematic reviews. BMJ, 372, n71. https://doi.org/10.1136/bmj.n71\n"
    )


def test_thesis_init_bilingual_tr_en_positive_and_negative(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ws_dir = tmp_path / "thesis-tr"
    code, init_res = _run_cli_json(
        capsys,
        [
            "init",
            str(ws_dir),
            "--pack",
            "thesis",
            "--locale",
            "tr",
            "--title",
            "Yüksek Lisans Tez Çalışması",
            "--json",
        ],
    )
    assert code == int(ExitCode.OK), init_res

    ws = Workspace.open(ws_dir)
    ws.save_catalog(_page_2021_catalog())
    write_text_utf8(ws.outputs_dir / "drafts" / "thesis.md", _make_valid_thesis_md())

    rep = validate_active_pack(ws, stage="defense-ready", strict=True)
    assert rep["ok"] is True, rep["errors"]
    bi = rep["checks"]["validators"]["thesis-structure"]["checks"]["bilingual_abstract"]
    assert bi["tr_found"]
    assert bi["en_found"]

    # Early proposal stage passes even without Findings chapter
    write_text_utf8(
        ws.outputs_dir / "drafts" / "thesis.md",
        _make_valid_thesis_md(include_findings=False, include_ethics=False),
    )
    assert validate_active_pack(ws, stage="proposal", strict=True)["ok"] is True

    # Negative 1: missing English Abstract + missing ethics + missing Findings at defense-ready
    write_text_utf8(
        ws.outputs_dir / "drafts" / "thesis.md",
        _make_valid_thesis_md(
            include_en_abstract=False, include_ethics=False, include_findings=False
        ),
    )
    bad_rep = validate_active_pack(ws, stage="defense-ready")
    assert bad_rep["ok"] is False
    joined = "\n".join(bad_rep["errors"])
    assert "English 'Abstract' section is missing" in joined
    assert "ethics/originality declaration missing" in joined
    assert "Required section missing: findings" in joined

    # Negative 2: copy-pasted identical TR & EN abstracts
    write_text_utf8(
        ws.outputs_dir / "drafts" / "thesis.md",
        _make_valid_thesis_md(identical_abstracts=True),
    )
    dup_rep = validate_active_pack(ws, stage="writing")
    assert dup_rep["ok"] is False
    assert any("identical text" in e for e in dup_rep["errors"])


# ---------------------------------------------------------------------------
# 6. Pack 4: grant-proposal (Work Packages & Budget Sum) Tests
# ---------------------------------------------------------------------------


def _make_valid_grant_md(
    *,
    wp_weights: tuple[int, int, int] = (30, 45, 25),
    wp3_end_month: int = 24,
    total_row: int = 100000,
    extra_budget_row: str = "",
    extra_body: str = "",
) -> str:
    return (
        "# Open Evidence Infrastructure Grant Proposal\n\n"
        f"## Executive Summary\n{_words(80, seed='grant')}.\n\n"
        "## 1. Objectives\n"
        "This project establishes an open, reproducible research verification engine addressing "
        "citation integrity gaps documented in prior synthesis literature (Page, 2021). "
        "Three measurable milestones evaluate precision, recall, and adoption.\n\n"
        "## 2. Methodology\n"
        "We combine deterministic metadata reconciliation, full-text span anchoring, and "
        "blinded multi-reviewer validation across 250 open-access articles. Statistical power "
        f"analysis confirms >= 90% power at alpha = 0.05 (Page, 2021). {extra_body}\n\n"
        "## 3. Work Packages\n"
        "| Work Package | Months | Lead | Deliverable | Weight (%) |\n"
        "| :--- | :---: | :--- | :--- | ---: |\n"
        f"| WP1: Protocol and Corpus | 1-6 | PI | Curated benchmark | {wp_weights[0]}% |\n"
        f"| WP2: Verification Engine | 7-18 | PI, Co-PI | Validated CLI | {wp_weights[1]}% |\n"
        f"| WP3: Evaluation | 19-{wp3_end_month} | PI, Team | Public release | "
        f"{wp_weights[2]}% |\n\n"
        "## 4. Risk Management\n"
        "| Risk | Mitigation / Plan B |\n"
        "| :--- | :--- |\n"
        "| API rate limits | Switch to local cached snapshots and institutional OAI-PMH |\n\n"
        "## 5. Budget Justification\n"
        "| Category | WP | Justification | Amount |\n"
        "| :--- | :---: | :--- | ---: |\n"
        "| Personnel | WP1-WP3 | Research engineer allocation | 60000 |\n"
        "| Compute and Storage | WP2 | Local verification workstation | 25000 |\n"
        "| Dissemination | WP3 | Open-access archiving and workshop | 15000 |\n"
        f"{extra_budget_row}"
        f"| Total | | | {total_row} |\n\n"
        "## 6. Expected Impact\n"
        "All software, schemas, and anonymized benchmark suites will be released under the MIT "
        "license to support transparent research evaluation across universities.\n\n"
        "## References\n"
        "1. Page, M. J. (2021). The PRISMA 2020 statement: an updated guideline for reporting "
        "systematic reviews. BMJ, 372, n71. https://doi.org/10.1136/bmj.n71\n"
    )


def test_grant_proposal_init_positive_negative_and_tr_locale(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ws_dir = tmp_path / "grant-en"
    code, init_res = _run_cli_json(
        capsys,
        [
            "init",
            str(ws_dir),
            "--pack",
            "grant-proposal",
            "--locale",
            "en",
            "--title",
            "Competitive Research Grant",
            "--json",
        ],
    )
    assert code == int(ExitCode.OK), init_res

    ws = Workspace.open(ws_dir)
    ws.save_catalog(_page_2021_catalog())
    cfg = ws.load_config()
    cfg.pack_config = {
        "max_months": 24,
        "budget": {
            "max_amount": 120000,
            "total": 100000,
            "items": {
                "Personnel": 60000,
                "Compute and Storage": 25000,
                "Dissemination": 15000,
            },
        },
    }
    ws.save_config(cfg)
    write_text_utf8(ws.outputs_dir / "drafts" / "grant-proposal.md", _make_valid_grant_md())

    rep = validate_active_pack(ws, stage="submission-ready", strict=True)
    assert rep["ok"] is True, rep["errors"]

    code, chk = _run_cli_json(capsys, ["pack", "check", "--workspace", str(ws_dir), "--json"])
    assert code == int(ExitCode.OK), chk

    # Negative: WP weights != 100%, duration cap, budget mismatch, excluded item, local link
    write_text_utf8(
        ws.outputs_dir / "drafts" / "grant-proposal.md",
        _make_valid_grant_md(
            wp_weights=(30, 40, 20),
            wp3_end_month=30,
            total_row=115000,
            extra_budget_row="| Entertainment | WP3 | Reception | 5000 |\n",
            extra_body="See [private](../notes.md) for draft figures.",
        ),
    )
    bad = validate_active_pack(ws, stage="budget-timeline")
    assert bad["ok"] is False
    joined = "\n".join(bad["errors"])
    assert "must sum to 100%" in joined
    assert "exceeds limit (24 months)" in joined
    assert "does not match Total row" in joined
    assert "Excluded budget category" in joined
    assert "Budget mismatch between pack_config" in joined
    assert "Relative/local Markdown link" in joined

    # Also verify Turkish locale works cleanly for grant-proposal
    ws_tr_dir = tmp_path / "grant-tr"
    code_tr, _ = _run_cli_json(
        capsys,
        [
            "init",
            str(ws_tr_dir),
            "--pack",
            "grant-proposal",
            "--locale",
            "tr",
            "--title",
            "Ulusal Proje Başvurusu",
            "--json",
        ],
    )
    assert code_tr == int(ExitCode.OK)
    ws_tr = Workspace.open(ws_tr_dir)
    ws_tr.save_catalog(_page_2021_catalog())
    tr_doc = (
        f"## Yönetici Özeti\n{_words(65, seed='proje')}.\n\n"
        "## 1. Amaç ve Hedefler\n"
        "Bu proje akademik doğrulama süreçlerinin tekrarlanabilir biçimde denetlenmesini "
        "hedeflemekte ve literatürdeki izlenebilirlik boşluğunu kapatmaktadır (Page, 2021).\n\n"
        "## 2. Yöntem\n"
        "Araştırmada 150 açık erişimli makale üzerinde doğrulama, kanıt eşleştirme, "
        "güven aralığı hesaplaması ve bağımsız değerlendirici tutarlılık analizi "
        "yürütülecektir; tüm süreç açık kodla kayıt altına alınır.\n\n"
        "## 3. Çalışma Takvimi\n"
        "| İş Paketi | Ay | Sorumlu | Çıktı | Katkı |\n"
        "| :--- | :---: | :--- | :--- | ---: |\n"
        "| İP1: Veri ve Protokol | 1-6 | Yürütücü | Veri seti | %40 |\n"
        "| İP2: Analiz ve Doğrulama | 7-12 | Ekip | Değerlendirme raporu | %60 |\n\n"
        "## 4. Risk Yönetimi\n"
        "| Risk | B Planı |\n| :--- | :--- |\n"
        "| Harici API erişim kısıtı | Yerel önbellek ve kurumsal OAI-PMH deposu kullanılır |\n\n"
        "## 5. Bütçe\n"
        "| Kalem | Gerekçe | Tutar |\n| :--- | :--- | ---: |\n"
        "| Sarf Malzemesi | İP1 veri toplama | 10.000 |\n"
        "| Hizmet Alımı | İP2 analiz desteği | 15.000 |\n"
        "| Toplam | | 25.000 |\n\n"
        "## 6. Yaygın Etki\n"
        "Üretilen tüm açık veri kümeleri, doğrulama betikleri ve değerlendirme "
        "ölçütleri MIT lisansı altında ulusal ve uluslararası araştırmacıların "
        "erişimine açılacaktır.\n\n"
        "## Kaynakça\n"
        "1. Page, M. J. (2021). The PRISMA 2020 statement: an updated guideline for reporting "
        "systematic reviews. BMJ, 372, n71. https://doi.org/10.1136/bmj.n71\n"
    )
    write_text_utf8(ws_tr.outputs_dir / "drafts" / "grant-proposal.md", tr_doc)
    tr_rep = validate_active_pack(ws_tr, stage="submission-ready", strict=True)
    assert tr_rep["ok"] is True, tr_rep["errors"]


# ---------------------------------------------------------------------------
# 7. Seamless Pack Switching via CLI with Zero Core Code Changes
# ---------------------------------------------------------------------------


def test_pack_switching_via_cli_zero_core_edits(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ws_dir = tmp_path / "switch-ws"
    code, _ = _run_cli_json(
        capsys,
        [
            "init",
            str(ws_dir),
            "--pack",
            "literature-review",
            "--locale",
            "en",
            "--title",
            "Multi-Pack Switch Test",
            "--json",
        ],
    )
    assert code == int(ExitCode.OK)

    expected_first_stage = {
        "literature-review": ("rules/prisma-2020.json", "protocol"),
        "journal-article": ("rules/imrad-styles.json", "scoping"),
        "thesis": ("rules/thesis-structure.json", "proposal"),
        "grant-proposal": ("rules/grant-generic.json", "concept"),
    }
    for pack_id, (expected_rules, first_stage) in expected_first_stage.items():
        code, res = _run_cli_json(
            capsys,
            ["pack", "enable", pack_id, "--workspace", str(ws_dir), "--json"],
        )
        assert code == int(ExitCode.OK), res
        assert res["data"]["active_pack"]["pack_id"] == pack_id
        assert res["data"]["active_pack"]["rules_file"] == expected_rules

        ws = Workspace.open(ws_dir)
        state = ws.load_state()
        assert state.pack_stage is not None
        assert state.pack_stage.pack_id == pack_id
        assert state.pack_stage.current_stage == first_stage


def test_prisma_reference_json_example_validates_against_workspace_config(
    tmp_path: Path,
) -> None:
    """DRIFT-SCHEMA-001: prisma-2020.md JSON example must wrap pack_config for WorkspaceConfig."""
    ref_path = (
        pack_root("literature-review")
        / "skills"
        / "literature-review-run-prisma"
        / "references"
        / "prisma-2020.md"
    )
    text = ref_path.read_text(encoding="utf-8")
    match = re.search(r"```json\s*(\{.*?\})\s*```", text, flags=re.DOTALL)
    assert match is not None
    patch = json.loads(match.group(1))
    assert "pack_config" in patch and "prisma" in patch["pack_config"]

    ws = Workspace.init_workspace(
        tmp_path / "prisma-schema-check",
        pack_id="literature-review",
        locale="en",
        title="PRISMA Config Validation",
    )
    merged = ws.load_config().model_dump(mode="json")
    merged["pack_config"] = patch["pack_config"]
    validated = WorkspaceConfig.model_validate(merged)
    assert validated.pack_config["prisma"]["studies_included"] == 18


def test_all_five_packs_zero_dead_v01_scripts_or_audit_gates_drifts() -> None:
    """V21-009 & V21-028: Zero legacy tools/*.py or broken 'ri audit gates' across all 5 packs."""
    legacy_re = re.compile(r"\btools/[A-Za-z0-9_-]+\.py\b")
    for pid in ALL_FIVE_PACKS:
        p_root = pack_root(pid)
        for md_path in sorted(p_root.rglob("*.md")):
            text = md_path.read_text(encoding="utf-8")
            assert legacy_re.search(text) is None, f"Dead v0.1 script ref in {md_path}"
            assert "ri audit gates" not in text, f"Broken 'ri audit gates' in {md_path}"
            assert "--gates " not in text, f"Broken '--gates' flag in {md_path}"


def test_prisma_level2_subsection_aggregation_and_turkish_labels_v22(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """V22-016 & V22-020: ## section aggregates ### prose + agglutinative TR PRISMA labels."""
    import xml.etree.ElementTree as ET

    from research_intel.export.prisma_flow import export_prisma_flow

    ws_dir = tmp_path / "lr-tr-v22"
    code, init_res = _run_cli_json(
        capsys,
        [
            "init",
            str(ws_dir),
            "--pack",
            "literature-review",
            "--locale",
            "tr",
            "--title",
            "Türkçe Sistematik Derleme Testi",
            "--with-templates",
            "--json",
        ],
    )
    assert code == int(ExitCode.OK), init_res
    ws = Workspace.open(ws_dir)
    assert ws.load_config().project_type == "systematic_review"

    # Turkish starter templates copied as review-protocol.md & systematic-review.md
    proto_tpl = (ws.outputs_dir / "drafts" / "review-protocol.md").read_text(encoding="utf-8")
    rev_tpl = (ws.outputs_dir / "drafts" / "systematic-review.md").read_text(encoding="utf-8")
    assert "Sistematik Derleme Protokolü" in proto_tpl
    assert "Yapılandırılmış Özet" in rev_tpl
    assert "Uygunluğu değerlendirilen raporlar" in rev_tpl

    ws.save_catalog(_page_2021_catalog())

    # Nested ### subsections under ## 2. Yöntem and ## 3. Bulgular (0 direct chars under ##)
    tr_review_md = (
        "# Kanıt Doğrulama Süreçleri Sistematik Derlemesi\n\n"
        f"## Yapılandırılmış Özet\n{_words(70, seed='derleme')}.\n\n"
        "## 1. Giriş\n"
        "Akademik literatürde atıf doğrulama ve kanıt izlenebilirliği süreçleri sistematik "
        "hatalara açıktır (Page, 2021). Bu çalışma, deterministik doğrulama akışlarının "
        "tekrarlanabilirlik üzerindeki etkisini bütüncül biçimde incelemektedir.\n\n"
        "## 2. Yöntem\n\n"
        "### 2.1 Protokol ve Kayıt\n"
        "Bu sistematik derleme PRISMA 2020 yönergesine uygun olarak tasarlanmış ve protokol "
        "tarama öncesinde kayıt altına alınmıştır.\n\n"
        "### 2.2 Uygunluk Ölçütleri\n"
        "Dahil etme ve dışlama ölçütleri hakemli ampirik araştırmaları kapsayacak biçimde "
        "önceden belirlenmiştir.\n\n"
        "### 2.3 Bilgi Kaynakları ve Arama Stratejisi\n"
        "OpenAlex, Crossref, Europe PMC ve TR Dizin veritabanlarında tekrarlanabilir Boolean "
        "tarama dizeleri yürütülmüştür.\n\n"
        "### 2.4 Seçim Süreci ve Yanlılık Riski\n"
        "İki bağımsız değerlendirici çift tarama yapmış ve yanlılık riski ile kalite "
        "değerlendirme süreçleri JBI aracıyla tamamlanmıştır.\n\n"
        "## 3. Bulgular\n\n"
        "### 3.1 Çalışma Seçimi\n"
        "Veri tabanlarından belirlenen 120 kayıttan mükerrerler çıkarıldıktan sonra 90 kayıt "
        "başlık ve özet düzeyinde taranmış, 15 çalışma derlemeye dahil edilmiştir (Page, 2021).\n\n"
        "| PRISMA 2020 Aşaması | Sayı |\n"
        "| :--- | ---: |\n"
        "| Veri tabanlarından belirlenen kayıtlar | 120 |\n"
        "| Tarama öncesi çıkarılan yinelenen kayıtlar | 30 |\n"
        "| Taranan kayıtlar (başlık ve özet) | 90 |\n"
        "| Başlık ve özette dışlanan kayıtlar | 60 |\n"
        "| Tam metni aranan raporlar | 30 |\n"
        "| Tam metnine erişilemeyen raporlar | 5 |\n"
        "| Uygunluğu değerlendirilen raporlar | 25 |\n"
        "| Tam metin değerlendirmesinde dışlanan raporlar | 10 |\n"
        "| Derlemeye dahil edilen çalışmalar | 15 |\n\n"
        "## 4. Tartışma\n"
        "Bulgular deterministik doğrulamanın atıf kusurlarını tutarlı biçimde azalttığını "
        "göstermektedir; sınırlılıklar tam metin erişim oranlarını ve tasarım heterojenliğini "
        "kapsamaktadır.\n\n"
        "## Kaynakça\n"
        "1. Page, M. J. (2021). The PRISMA 2020 statement: an updated guideline for reporting "
        "systematic reviews. BMJ, 372, n71. https://doi.org/10.1136/bmj.n71\n"
    )
    write_text_utf8(ws.outputs_dir / "drafts" / "systematic-review.md", tr_review_md)

    rep = validate_active_pack(ws, stage="audit", strict=True)
    assert rep["ok"] is True, rep["errors"]
    prisma_tbl = rep["checks"]["validators"]["prisma-2020"]["checks"]["prisma_table"]
    assert prisma_tbl["records_identified"] == 120
    assert prisma_tbl["duplicates_removed"] == 30
    assert prisma_tbl["records_excluded_title_abstract"] == 60
    assert prisma_tbl["reports_assessed"] == 25
    assert prisma_tbl["reports_excluded_fulltext"] == 10
    assert prisma_tbl["studies_included"] == 15

    # Empty ### subsections under ## 2. Yöntem still fail closed (heading text does not inflate)
    empty_sub_md = tr_review_md.replace(
        "Bu sistematik derleme PRISMA 2020 yönergesine uygun olarak tasarlanmış ve protokol "
        "tarama öncesinde kayıt altına alınmıştır.",
        "",
    ).replace(
        "Dahil etme ve dışlama ölçütleri hakemli ampirik araştırmaları kapsayacak biçimde "
        "önceden belirlenmiştir.",
        "",
    ).replace(
        "OpenAlex, Crossref, Europe PMC ve TR Dizin veritabanlarında tekrarlanabilir Boolean "
        "tarama dizeleri yürütülmüştür.",
        "",
    ).replace(
        "İki bağımsız değerlendirici çift tarama yapmış ve yanlılık riski ile kalite "
        "değerlendirme süreçleri JBI aracıyla tamamlanmıştır.",
        "",
    )
    write_text_utf8(ws.outputs_dir / "drafts" / "systematic-review.md", empty_sub_md)
    bad_empty = validate_active_pack(ws, stage="audit")
    assert bad_empty["ok"] is False
    assert any("2. Yöntem" in err and "too short" in err for err in bad_empty["errors"])

    # Turkish PRISMA flow export (--locale auto resolves tr from workspace + explicit en override)
    code_tr, pf_tr = _run_cli_json(
        capsys,
        ["export", "prisma-flow", "--format", "both", "--workspace", str(ws_dir), "--json"],
    )
    assert code_tr == int(ExitCode.OK), pf_tr
    assert pf_tr["data"]["locale"] == "tr"
    assert "Veri tabanları ve kayıt dizinleri" in pf_tr["data"]["mermaid"]
    assert "Derlemeye dahil edilen çalışmalar" in pf_tr["data"]["mermaid"]
    assert "<" not in pf_tr["data"]["mermaid"]
    assert "PRISMA 2020 akış diyagramı" in pf_tr["data"]["svg"]
    ET.fromstring(pf_tr["data"]["svg"].encode("utf-8"))

    code_en, pf_en = _run_cli_json(
        capsys,
        [
            "export",
            "prisma-flow",
            "--format",
            "both",
            "--locale",
            "en",
            "--workspace",
            str(ws_dir),
            "--json",
        ],
    )
    assert code_en == int(ExitCode.OK), pf_en
    assert pf_en["data"]["locale"] == "en"
    assert "Identification of studies via databases and registers" in pf_en["data"]["mermaid"]
    assert "Studies included in review" in pf_en["data"]["svg"]

    # Direct export_prisma_flow on counts dict respects locale="tr" vs default "en"
    sample_counts = pf_tr["data"]["counts"]
    assert "Studies included in review" in export_prisma_flow(sample_counts)["mermaid"]
    assert "Derlemeye dahil edilen çalışmalar" in export_prisma_flow(
        sample_counts, locale="tr"
    )["mermaid"]


def test_prisma_flow_limit_truncated_count_not_counted_as_duplicates_v22(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """V22-020: SearchLogEntry.limit_truncated_count goes to other_removed, not duplicates."""
    from types import SimpleNamespace

    from research_intel.audit import screening as screening_mod
    from research_intel.export.prisma_flow import (
        compute_prisma_counts,
        validate_prisma_flow_counts,
    )

    ws = Workspace.init_workspace(
        tmp_path / "lr-trunc", pack_id="literature-review", locale="tr", title="Limit Trunc Test"
    )
    ws.save_catalog(_page_2021_catalog())

    fake_entry = SimpleNamespace(
        saved=True,
        branch="database_register",
        raw_count=10,
        limit_truncated_count=6,
        per_provider_counts={"openalex": 10},
        source_ids=["src-page-2021"],
    )
    monkeypatch.setattr(screening_mod, "load_search_log", lambda _ws: [fake_entry])

    counts = compute_prisma_counts(ws)
    db = counts["database_register"]
    assert db["records_identified"] == 10
    assert db["other_removed_before_screening"] == 6
    assert db["duplicates_removed"] == 3
    assert db["records_awaiting_screening"] == 1
    errs, _warns = validate_prisma_flow_counts(counts)
    assert errs == []


# ---------------------------------------------------------------------------
# 8. R23-027: Generic Domain Pack Validator & Runner Hardening Tests
# ---------------------------------------------------------------------------


def test_r23_027_prisma_column_picker_images_and_dual_branch_config(tmp_path: Path) -> None:
    ws = Workspace.init_workspace(
        tmp_path / "lr-r23", pack_id="literature-review", locale="en", title="PRISMA R23"
    )
    ws.save_catalog(_page_2021_catalog())

    # 1. Table with "Description" column does not collide with "n" + embedded SVG image passes
    md_desc_col = _make_valid_prisma_review_md(
        extra_text="![PRISMA Flow](outputs/prisma/prisma-flow.svg)"
    ).replace(
        "| PRISMA 2020 Stage | Count |\n"
        "| :--- | ---: |\n"
        "| Records identified from databases | 100 |\n"
        "| Duplicates removed before screening | 20 |\n"
        "| Records screened (title and abstract) | 80 |\n"
        "| Records excluded at title/abstract screening | 55 |\n"
        "| Reports sought for retrieval | 25 |\n"
        "| Reports not retrieved | 3 |\n"
        "| Reports assessed for eligibility (full text) | 22 |\n"
        "| Reports excluded after full-text assessment | 10 |\n"
        "| Studies included in review | 12 |",
        "| Stage | Description | Count (n) |\n"
        "| :--- | :--- | ---: |\n"
        "| Records identified from databases | Databases searched | 100 |\n"
        "| Duplicates removed before screening | Removed 20 duplicates | 20 |\n"
        "| Records screened (title and abstract) | Title/abstract pass | 80 |\n"
        "| Records excluded at title/abstract screening | Out of scope | 55 |\n"
        "| Reports sought for retrieval | Full texts sought | 25 |\n"
        "| Reports not retrieved | Paywalled PDFs | 3 |\n"
        "| Reports assessed for eligibility (full text) | Assessed | 22 |\n"
        "| Reports excluded after full-text assessment | Wrong design | 10 |\n"
        "| Studies included in review | Included | 12 |",
    )
    write_text_utf8(ws.outputs_dir / "drafts" / "systematic-review.md", md_desc_col)
    rep_tbl = validate_active_pack(ws, stage="audit", strict=True)
    assert rep_tbl["ok"] is True, rep_tbl["errors"]

    # 2. Dual-branch pack_config["prisma"] satisfies counts without requiring a Markdown table
    cfg = ws.load_config()
    cfg.pack_config["prisma"] = {
        "database_register": {
            "records_identified": 100,
            "duplicates_removed": 20,
            "other_removed_before_screening": 0,
            "records_awaiting_screening": 0,
            "records_screened": 80,
            "records_excluded_title_abstract": 55,
            "reports_sought": 25,
            "reports_not_retrieved": 3,
            "reports_awaiting_assessment": 0,
            "reports_assessed": 22,
            "reports_excluded_fulltext": 10,
            "reports_included": 12,
            "exclusion_reasons": {"wrong_study_design_research_type": 10},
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
        "studies_included": 12,
        "reports_of_included_studies": 12,
        "conflicts_pending": {"title_abstract": 0, "full_text": 0},
    }
    ws.save_config(cfg)
    md_no_table = re.sub(
        r"\| Stage \|.*?\n\n",
        "All 12 included studies passed full-text eligibility verification with zero "
        "conflicts.\n\n",
        md_desc_col,
        flags=re.DOTALL,
    )
    write_text_utf8(ws.outputs_dir / "drafts" / "systematic-review.md", md_no_table)
    rep_dual = validate_active_pack(ws, stage="audit", strict=True)
    assert rep_dual["ok"] is True, rep_dual["errors"]

    # 3. Cross-check catches mismatch between dual-branch pack_config and Markdown table
    write_text_utf8(
        ws.outputs_dir / "drafts" / "systematic-review.md",
        _make_valid_prisma_review_md(included=11).replace(
            "| Reports excluded after full-text assessment | 10 |",
            "| Reports excluded after full-text assessment | 11 |",
        ),
    )
    rep_mismatch = validate_active_pack(ws, stage="audit")
    assert rep_mismatch["ok"] is False
    assert any("mismatch between dual-branch pack_config" in e for e in rep_mismatch["errors"])

    # 4. Linked image targeting a local file is still caught as relative link
    write_text_utf8(
        ws.outputs_dir / "drafts" / "systematic-review.md",
        md_no_table.replace(
            "![PRISMA Flow](outputs/prisma/prisma-flow.svg)",
            "[![PRISMA Flow](outputs/prisma/prisma-flow.svg)](../secret-notes.md)",
        ),
    )
    rep_bad_link = validate_active_pack(ws, stage="audit")
    assert rep_bad_link["ok"] is False
    assert any("Relative/local Markdown link" in e for e in rep_bad_link["errors"])


def test_r23_027_vancouver_guard_apa_inline_code_keywords_locale_numbers_and_grant(
    tmp_path: Path,
) -> None:
    from research_intel.packs.generic_validators import _parse_number

    # 1. Locale-aware _parse_number ("1.500" EN = 1.5, TR = 1500.0)
    assert _parse_number("1.500", locale="en") == pytest.approx(1.5)
    assert _parse_number("1.500", locale="tr") == pytest.approx(1500.0)
    assert _parse_number("1,500", locale="en") == pytest.approx(1500.0)
    assert _parse_number("1,500", locale="tr") == pytest.approx(1.5)
    assert _parse_number("1.200.000", locale="en") == pytest.approx(1_200_000.0)

    # 2. Vancouver ignores ages (18-25), Group A (12), (1) first, (2) second, value of (95)
    ws_ja = Workspace.init_workspace(
        tmp_path / "ja-r23", pack_id="journal-article", locale="en", title="Journal R23"
    )
    ws_ja.save_catalog(_page_2021_catalog())
    cfg = ws_ja.load_config()
    cfg.pack_config["style_profile"] = "vancouver"
    ws_ja.save_config(cfg)
    van_ref = (
        "1. Page MJ. The PRISMA 2020 statement: an updated guideline for reporting "
        "systematic reviews. BMJ. 2021;372:n71. https://doi.org/10.1136/bmj.n71"
    )
    van_md = _make_valid_imrad_md(cite_token="(1)", ref_line=van_ref).replace(
        "verification, reproducibility, systematic auditing, academic integrity",
        "clinical trials, randomized; meta-analysis; reporting, bias",
    ).replace(
        "false-positive blocks on valid catalog entries.",
        "false-positive blocks on valid catalog entries among participants of ages (18-25) "
        "in Group A (12) with accuracy (95) across steps: (1) planning and (2) auditing.",
    )
    write_text_utf8(ws_ja.outputs_dir / "drafts" / "imrad-manuscript.md", van_md)
    rep_van = validate_active_pack(ws_ja, stage="submit", strict=True)
    assert rep_van["ok"] is True, rep_van["errors"]

    # Missing Keywords triggers warning (and fails strict)
    van_no_kw = re.sub(r"\*\*Keywords:\*\*[^\n]+\n\n", "", van_md)
    write_text_utf8(ws_ja.outputs_dir / "drafts" / "imrad-manuscript.md", van_no_kw)
    rep_no_kw = validate_active_pack(ws_ja, stage="submit", strict=False)
    assert rep_no_kw["ok"] is True
    assert any("keywords line missing" in w.lower() for w in rep_no_kw["warnings"])
    assert validate_active_pack(ws_ja, stage="submit", strict=True)["ok"] is False

    # APA 7 ignores inline code `[1]`
    cfg.pack_config["style_profile"] = "apa7"
    ws_ja.save_config(cfg)
    apa_ref = (
        "Page, M. J. (2021). The PRISMA 2020 statement: an updated guideline for reporting "
        "systematic reviews. BMJ, 372, n71. https://doi.org/10.1136/bmj.n71"
    )
    apa_md = _make_valid_imrad_md(cite_token="(Page, 2021)", ref_line=apa_ref).replace(
        "false-positive blocks on valid catalog entries.",
        "false-positive blocks when parsing inline token `[1]` inside code spans.",
    )
    write_text_utf8(ws_ja.outputs_dir / "drafts" / "imrad-manuscript.md", apa_md)
    assert validate_active_pack(ws_ja, stage="audit", strict=True)["ok"] is True

    # 3. Thesis enforces bilingual_abstract keywords_min / keywords_max
    ws_th = Workspace.init_workspace(
        tmp_path / "th-r23", pack_id="thesis", locale="tr", title="Thesis R23"
    )
    ws_th.save_catalog(_page_2021_catalog())
    bad_kw_thesis = _make_valid_thesis_md().replace(
        "evidence verification, reproducibility, academic integrity, thesis auditing",
        "only-one-keyword",
    )
    write_text_utf8(ws_th.outputs_dir / "drafts" / "thesis.md", bad_kw_thesis)
    rep_th_bad = validate_active_pack(ws_th, stage="defense-ready")
    assert rep_th_bad["ok"] is False
    assert any("Keyword count (1)" in e for e in rep_th_bad["errors"])

    # 4. Grant: "Budget Category" vs "Amount (EUR)" + ISO "2026-01 to 2026-06" date-year guard
    ws_gr = Workspace.init_workspace(
        tmp_path / "gr-r23", pack_id="grant-proposal", locale="en", title="Grant R23"
    )
    ws_gr.save_catalog(_page_2021_catalog())
    gr_md = (
        _make_valid_grant_md()
        .replace(
            "| WP1: Protocol and Corpus | 1-6 | PI | Curated benchmark | 30% |\n"
            "| WP2: Verification Engine | 7-18 | PI, Co-PI | Validated CLI | 45% |\n"
            "| WP3: Evaluation | 19-24 | PI, Team | Public release | 25% |",
            "| WP1: Protocol and Corpus | 2026-01 to 2026-06 | PI | Curated benchmark | 30% |\n"
            "| WP2: Verification Engine | 2026-07 to 2027-06 | PI, Co-PI | Validated CLI | 45% |\n"
            "| WP3: Evaluation | 2027-07 to 2027-12 | PI, Team | Public release | 25% |",
        )
        .replace(
            "| Category | WP | Justification | Amount |",
            "| Budget Category | WP | Justification | Amount (EUR) |",
        )
    )
    write_text_utf8(ws_gr.outputs_dir / "drafts" / "grant-proposal.md", gr_md)
    rep_gr = validate_active_pack(ws_gr, stage="submission-ready", strict=True)
    assert rep_gr["ok"] is True, rep_gr["errors"]
    assert (
        rep_gr["checks"]["validators"]["grant-proposal"]["checks"]["work_plan"]["max_month"] == 24
    )

    # 5. Runner fails fast on invalid --stage without executing validators
    bad_stage = validate_active_pack(ws_gr, stage="nonexistent-stage")
    assert bad_stage["ok"] is False
    assert len(bad_stage["errors"]) == 1
    assert "Unknown stage" in bad_stage["errors"][0]
    assert bad_stage["checks"]["validators"] == {}

