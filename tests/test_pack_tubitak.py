"""Comprehensive tests for Declarative Domain Pack Engine & TÜBİTAK 2209-A Pack #1."""

from __future__ import annotations

import importlib.util
import json
import shutil
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from research_intel.cli.app import main as cli_main
from research_intel.core.io_utils import write_text_utf8
from research_intel.core.workspace import Workspace
from research_intel.packs import (
    T07_TEMPLATE_SHA256_16,
    TUBITAK_2209A_PACK_ID,
    RedirectBlockedError,
    fetch_allowlisted,
    get_pack,
    is_domain_allowed,
    list_packs,
    pack_root,
    validate_active_pack,
    validate_pack_manifest,
    validate_t07_report,
    validate_tybs_application,
    verify_t07_template_hash,
    watch_call_sources,
)
from research_intel.schemas import (
    CliEnvelope,
    CslAuthor,
    CslIssued,
    CslItem,
    EvidenceTier,
    ExitCode,
    PackManifest,
    SourceCatalog,
    SourceIdentifiers,
    SourceRecord,
    SourceVerification,
    VerificationStatus,
)


def _run_cli_json(
    capsys: pytest.CaptureFixture[str], argv: list[str]
) -> tuple[int, dict[str, Any]]:
    code = cli_main(argv)
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    CliEnvelope.model_validate(payload)
    return code, payload


def _make_valid_tybs_md(
    *,
    title: str = "Açık Veri Temelli Türkçe Akademik Kanıt Doğrulama Yönteminin İncelenmesi",
    ref_line: str = (
        "1. Cohen, J. 1960. “A Coefficient of Agreement for Nominal Scales”, "
        "Educational and Psychological Measurement, 20 (1), 37–46. "
        "https://doi.org/10.1177/001316446002000104"
    ),
    work_plan_rows: str | None = None,
    extra_body: str = "",
) -> str:
    long_sec_11 = (
        "Bilimsel çalışmalarda kaynak doğrulama süreçleri araştırma bütünlüğünün temelini "
        "oluşturur (Cohen, 1960). Mevcut Türkçe akademik iş akışlarında kanıt katmanlarının "
        "sistematik biçimde denetlenmesi eksik kalmaktadır. Bu araştırma sorusu kapsamında "
        "ölçülebilir doğrulama ölçütlerinin etkinliği sınanacak, literatürdeki boşluk "
        "deterministik denetim katmanı ile giderilecektir. Ulusal öncelikli alanlarla uyumlu "
        "biçimde açık bilim ilkeleri gözetilir."
    )
    long_sec_12 = (
        "Bu projenin temel amacı, öğrenci araştırma projelerinde kaynak doğrulama ve iddia-kanıt "
        "tutarlılığını en az %95 doğrulukla denetleyen tekrarlanabilir bir çerçeve geliştirmektir. "
        "Hedef 1 kapsamında 120 akademik kaynaktan oluşan ölçüt veri seti oluşturulacaktır. "
        "Hedef 2 kapsamında en az 3 farklı değerlendirici arasında Cohen kappa katsayısı 0,80 ve "
        "üzeri tutarlılık düzeyine ulaşılacaktır. Tüm hedefler 10 ay içinde tamamlanacaktır."
    )
    long_sec_2 = (
        "Araştırma tasarımı nicel karşılaştırmalı değerlendirme yaklaşımına dayanır (Cohen, 1960). "
        "Bağımsız değişken doğrulama yöntemi türü, bağımlı değişkenler ise kesinlik, duyarlılık "
        "ve F1 puanıdır. Örneklem rastgele tabakalı seçimle belirlenen 120 yayından oluşur. "
        "İstatistiksel analizlerde Wilson güven aralıkları, McNemar sınaması ve Holm düzeltmesi "
        "kullanılacak, tüm veriler gizlilik ve etik ilkeler doğrultusunda işlenecektir."
    )
    abstract = (
        "Bu araştırma önerisi, akademik çalışmalarda kaynak doğrulama ve kanıt izlenebilirliği "
        "için deterministik bir yöntem geliştirmeyi amaçlar. Yöntem olarak 120 bilimsel yayın "
        "üzerinde nicel değerlendirme ve Wilson güven aralığı analizi planlanmıştır. "
        "Proje yönetimi üç iş paketi halinde 10 ayda tamamlanacaktır. Yaygın etki kapsamında "
        "açık kaynak kod ve tekrarlanabilir veri seti paylaşılacaktır."
    )
    wp = work_plan_rows or (
        "| 1-3 | İP1: Veri seti tasarımı ve protokol | Yürütücü | 120 kayıt — %30 |\n"
        "| 4-7 | İP2: Doğrulama deneyleri ve analiz | Yürütücü, Ortak | F1 ≥ %90 — %40 |\n"
        "| 8-10 | İP3: Değerlendirme ve açık arşivleme | Yürütücü, Danışman | Kappa ≥ 0,80 — %30 |"
    )
    return (
        f"## Başlık\n{title}\n\n"
        "## Anahtar Kelimeler\n"
        "akademik doğrulama, kanıt izlenebilirliği, açık bilim, değerlendirme\n\n"
        f"## Özet\n{abstract}\n\n"
        f"## 1.1 Konunun Önemi ve Araştırma Önerisinin Bilimsel Niteliği\n"
        f"{long_sec_11}\n{extra_body}\n\n"
        f"## 1.2 Amaç ve Hedefler\n{long_sec_12}\n\n"
        f"## 2. Yöntem\n{long_sec_2}\n\n"
        "## 3.1 Çalışma Takvimi\n"
        "| Proje Süresi (Ay) | Faaliyetler | Kim(ler) Tarafından Gerçekleştirileceği | "
        "Başarı Ölçütü ve Katkısı |\n"
        "| --- | --- | --- | --- |\n"
        f"{wp}\n\n"
        "## 3.2 Risk Yönetimi\n"
        "| Risk | B planı |\n| --- | --- |\n| API kesintisi | Çevrimdışı önbellek |\n\n"
        "## 3.3 Araştırma Olanakları\n"
        "| Altyapı | Amaç |\n| --- | --- |\n| Bölüm laboratuvarı | Analiz |\n\n"
        "## 4. Araştırma Önerisinin Yaygın Etkisi\n"
        "| Kategori | Çıktı |\n| --- | --- |\n| Bilimsel/Akademik | Makale |\n\n"
        f"## Kaynakça\n{ref_line}\n"
    )


def _cohen_catalog() -> SourceCatalog:
    rec = SourceRecord(
        source_id="src-cohen-1960",
        citekey="Cohen1960",
        csl=CslItem(
            id="Cohen1960",
            type="article-journal",
            title="A Coefficient of Agreement for Nominal Scales",
            author=[CslAuthor(family="Cohen", given="Jacob")],
            issued=CslIssued(date_parts=[[1960]]),
            container_title="Educational and Psychological Measurement",
            volume=20,
            issue=1,
            page="37-46",
            DOI="10.1177/001316446002000104",
        ),
        identifiers=SourceIdentifiers(doi="10.1177/001316446002000104"),
        evidence_tier=EvidenceTier.L2_ABSTRACT_ONLY,
        lifecycle_status="verified",
        verification=SourceVerification(
            status=VerificationStatus.VERIFIED,
            retraction_status="clean",
            vor_status="vor",
            sources_consulted=["crossref"],
        ),
    )
    return SourceCatalog(sources=[rec])


# ---------------------------------------------------------------------------
# 1. Pack Discovery, PackManifest Validation & Tamper Detection
# ---------------------------------------------------------------------------


def test_pack_discovery_and_manifest_contract() -> None:
    packs = list_packs()
    ids = [p.pack_id for p in packs]
    assert TUBITAK_2209A_PACK_ID in ids

    manifest = get_pack(TUBITAK_2209A_PACK_ID)
    assert isinstance(manifest, PackManifest)
    assert manifest.pack_id == "tubitak-2209a"
    assert manifest.version == "1.0.0"
    assert manifest.supported_locales == ["tr"]
    assert manifest.disclosure_policy is not None
    assert manifest.disclosure_policy.default_format == "tubitak-uyz"

    # Exact 3 canonical Pack #1 skill names
    skill_names = [s.materialized_name for s in manifest.skills]
    assert skill_names == [
        "tubitak-2209a-prepare-proposal",
        "tubitak-2209a-prepare-final-report",
        "tubitak-2209a-sync-call-rules",
    ]

    # Workflow stages (linear 7 stages)
    assert manifest.workflow_stages is not None
    assert manifest.workflow_stages.mode == "linear"
    stage_ids = [s.id for s in manifest.workflow_stages.stages]
    assert stage_ids == [
        "scoping",
        "discovery",
        "proposal",
        "tybs-check",
        "advisor-review",
        "execution",
        "final-report",
    ]

    # Section equivalence map closing BUG-07
    roles = {r.role for r in manifest.section_equivalence_map}
    expected_roles = {
        "ozet",
        "onem_literatur",
        "amac",
        "yontem",
        "takvim",
        "risk",
        "olanaklar",
        "yaygin_etki",
    }
    assert expected_roles <= roles

    # Full manifest & bundled asset SHA-256 validation passes
    report = validate_pack_manifest(TUBITAK_2209A_PACK_ID)
    assert report["ok"] is True, report["errors"]
    assert report["checks"]["templates"]["t07-final-report"]["ok"] is True


def test_pack_manifest_detects_tampered_template_hash(tmp_path: Path) -> None:
    src_pack = pack_root(TUBITAK_2209A_PACK_ID)
    dst_packs = tmp_path / "packs"
    dst_pack = dst_packs / TUBITAK_2209A_PACK_ID
    shutil.copytree(src_pack, dst_pack)

    # Corrupt T07 DOCX bytes
    tpl = dst_pack / "templates" / "official-report-template.docx"
    tpl.write_bytes(tpl.read_bytes() + b"TAMPERED")

    report = validate_pack_manifest(TUBITAK_2209A_PACK_ID, packs_dir=dst_packs)
    assert report["ok"] is False
    assert any("SHA-256 mismatch" in err for err in report["errors"])


# ---------------------------------------------------------------------------
# 2. TYBS Validators: BUG-01 (TÜBİTAK + APA DOI), BUG-05 (Başlık brand ban),
#    Work Plan 100%, Forbidden Steps, Budget Cap
# ---------------------------------------------------------------------------


def test_tybs_valid_passes_and_bug01_dual_tubitak_apa_doi() -> None:
    catalog = _cohen_catalog()

    # 1. Valid TÜBİTAK format WITH DOI -> passes
    md_tubitak_ok = _make_valid_tybs_md()
    res_ok = validate_tybs_application(
        md_text=md_tubitak_ok,
        catalog=catalog,
        budget={"total_tl": 8000, "items": {"Sarf Malzemesi": 5000, "Ulaşım": 3000}},
        tybs_mode=True,
    )
    assert res_ok["ok"] is True, res_ok["errors"]

    # 2. TÜBİTAK format WITHOUT DOI -> MUST fail (BUG-01)
    ref_tubitak_no_doi = (
        "1. Cohen, J. 1960. “A Coefficient of Agreement for Nominal Scales”, "
        "Educational and Psychological Measurement, 20 (1), 37–46."
    )
    res_tubitak_fail = validate_tybs_application(
        md_text=_make_valid_tybs_md(ref_line=ref_tubitak_no_doi),
        catalog=catalog,
        tybs_mode=True,
    )
    assert res_tubitak_fail["ok"] is False
    assert any("DOI'li kaynakta DOI yok" in e for e in res_tubitak_fail["errors"])

    # 3. APA format WITH DOI -> passes
    ref_apa_ok = (
        "1. Cohen, J. (1960). A Coefficient of Agreement for Nominal Scales. "
        "Educational and Psychological Measurement, 20(1), 37–46. "
        "https://doi.org/10.1177/001316446002000104"
    )
    res_apa_ok = validate_tybs_application(
        md_text=_make_valid_tybs_md(ref_line=ref_apa_ok),
        catalog=catalog,
        tybs_mode=True,
    )
    assert res_apa_ok["ok"] is True, res_apa_ok["errors"]

    # 4. APA format WITHOUT DOI -> MUST fail (BUG-01)
    ref_apa_no_doi = (
        "1. Cohen, J. (1960). A Coefficient of Agreement for Nominal Scales. "
        "Educational and Psychological Measurement, 20(1), 37–46."
    )
    res_apa_fail = validate_tybs_application(
        md_text=_make_valid_tybs_md(ref_line=ref_apa_no_doi),
        catalog=catalog,
        tybs_mode=True,
    )
    assert res_apa_fail["ok"] is False
    assert any("DOI'li kaynakta DOI yok" in e for e in res_apa_fail["errors"])


def test_tybs_bug05_brand_ban_scans_baslik_and_body() -> None:
    catalog = _cohen_catalog()

    # Brand in Başlık MUST be caught (BUG-05)
    md_bad_title = _make_valid_tybs_md(
        title="OpenAI ChatGPT Tabanlı Akademik Kaynak İnceleme Platformu"
    )
    res_title = validate_tybs_application(md_text=md_bad_title, catalog=catalog, tybs_mode=True)
    assert res_title["ok"] is False
    assert any("OpenAI" in e for e in res_title["errors"])
    assert any("ChatGPT" in e for e in res_title["errors"])

    # Brand in body + relative Markdown link
    md_bad_body = _make_valid_tybs_md(
        extra_body="Model olarak Claude kullanılacak ve [detay](../notes.md) dosyasına bakılır."
    )
    res_body = validate_tybs_application(md_text=md_bad_body, catalog=catalog, tybs_mode=True)
    assert res_body["ok"] is False
    assert any("Claude" in e for e in res_body["errors"])
    assert any("İç kimlik/bağlantı" in e for e in res_body["errors"])


def test_tybs_work_plan_100_sum_forbidden_steps_and_budget_cap() -> None:
    catalog = _cohen_catalog()

    # Contribution sum = 85 (not 100), duration = 15 (>12), forbidden step "Literatür taraması"
    bad_wp = (
        "| 1-3 | İP1: Literatür taraması | Yürütücü | 20 makale — %35 |\n"
        "| 4-15 | İP2: Sonuç raporu yazımı | Yürütücü | Rapor — %50 |"
    )
    res_wp = validate_tybs_application(
        md_text=_make_valid_tybs_md(work_plan_rows=bad_wp),
        catalog=catalog,
        budget={
            "total_tl": 15000,
            "items": {"Sarf Malzemesi": 10000, "Konferans katılım": 2000},
        },
        tybs_mode=True,
    )
    assert res_wp["ok"] is False
    joined = "\n".join(res_wp["errors"])
    assert "Katkı toplamı %100" in joined
    assert "Takvim ≤12 ay" in joined
    assert "yasak iş adımı" in joined
    assert "Bütçe ≤12000 TL" in joined
    assert "Bütçe kalemleri toplamı" in joined
    assert "Bütçe dışı gider kalemi" in joined


# ---------------------------------------------------------------------------
# 3. T07 Template SHA-256 & Sample Report Fixture Validation
# ---------------------------------------------------------------------------


def test_t07_template_sha256_and_sample_report_fixture(tmp_path: Path) -> None:
    hash_res = verify_t07_template_hash()
    assert hash_res["ok"] is True
    assert hash_res["actual_sha256_16"] == T07_TEMPLATE_SHA256_16

    # Load fixture module cleanly from packs/tubitak-2209a/fixtures/sample_report.py
    fixture_path = pack_root(TUBITAK_2209A_PACK_ID) / "fixtures" / "sample_report.py"
    spec = importlib.util.spec_from_file_location("tubitak_sample_report", fixture_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    valid_docx = tmp_path / "valid-t07.docx"
    mod.build(broken=False, out=valid_docx)
    rep_valid = validate_t07_report(valid_docx)
    assert rep_valid["ok"] is True, rep_valid["errors"]
    assert rep_valid["checks"]["template"]["actual_sha256_16"] == "8401F2AE6E0E8D08"
    assert rep_valid["checks"]["captions"] == {"Şekil": [1], "Tablo": [1]}
    assert rep_valid["checks"]["empty_sections"] == []

    broken_docx = tmp_path / "broken-t07.docx"
    mod.build(broken=True, out=broken_docx)
    rep_broken = validate_t07_report(broken_docx)
    assert rep_broken["ok"] is False
    joined = "\n".join(rep_broken["errors"])
    assert "Tablo 2" in joined
    assert "ozturk" in joined
    assert "DOĞRULANMADI" in joined


# ---------------------------------------------------------------------------
# 4. Offline respx URL Watch & Redirect Allowlist Blocking
# ---------------------------------------------------------------------------


def test_url_watch_allowlist_and_redirect_blocking() -> None:
    assert is_domain_allowed("https://tubitak.gov.tr/a.pdf", ["tubitak.gov.tr"]) is True
    assert is_domain_allowed("https://www.tubitak.gov.tr/a.pdf", ["tubitak.gov.tr"]) is True
    assert is_domain_allowed("https://eviltubitak.gov.tr/a.pdf", ["tubitak.gov.tr"]) is False
    assert is_domain_allowed("file:///etc/passwd", ["tubitak.gov.tr"]) is False

    with respx.mock(assert_all_called=False) as mock:
        # 1. Safe same-domain redirect succeeds
        mock.get("https://tubitak.gov.tr/start.pdf").mock(
            return_value=httpx.Response(
                302, headers={"Location": "https://www.tubitak.gov.tr/final.pdf"}
            )
        )
        mock.get("https://www.tubitak.gov.tr/final.pdf").mock(
            return_value=httpx.Response(200, content=b"OFFICIAL-PDF-BYTES")
        )
        data, final_url = fetch_allowlisted(
            "https://tubitak.gov.tr/start.pdf",
            allowed_domains=["tubitak.gov.tr"],
        )
        assert data == b"OFFICIAL-PDF-BYTES"
        assert final_url == "https://www.tubitak.gov.tr/final.pdf"

        # 2. Cross-domain redirect MUST be blocked with RedirectBlockedError
        mock.get("https://tubitak.gov.tr/evil-redir.pdf").mock(
            return_value=httpx.Response(
                302, headers={"Location": "https://cdn.evil.example/payload.pdf"}
            )
        )
        with pytest.raises(RedirectBlockedError, match="non-allowlisted domain"):
            fetch_allowlisted(
                "https://tubitak.gov.tr/evil-redir.pdf",
                allowed_domains=["tubitak.gov.tr"],
            )


def test_watch_call_sources_offline_respx(tmp_path: Path) -> None:
    # Build an isolated copy of the pack with a concise 3-source rules file
    src_pack = pack_root(TUBITAK_2209A_PACK_ID)
    dst_packs = tmp_path / "packs"
    dst_pack = dst_packs / TUBITAK_2209A_PACK_ID
    shutil.copytree(src_pack, dst_pack)

    from research_intel.core.io_utils import sha256_bytes

    doc_ok_bytes = b"UNCHANGED-DOC"
    doc_ok_hash16 = sha256_bytes(doc_ok_bytes)[:16].upper()
    rules_path = dst_pack / "rules" / "2209a-2026.json"
    rules = json.loads(rules_path.read_text(encoding="utf-8"))
    rules["sources"] = [
        {
            "id": "T01",
            "name": "Same",
            "url": "https://tubitak.gov.tr/ok.pdf",
            "sha256_16": doc_ok_hash16,
        },
        {
            "id": "T02",
            "name": "Changed",
            "url": "https://tubitak.gov.tr/ch.pdf",
            "sha256_16": "0000000000000000",
        },
        {
            "id": "T03",
            "name": "BlockedRedir",
            "url": "https://tubitak.gov.tr/redir.pdf",
            "sha256_16": None,
        },
    ]
    rules_path.write_text(json.dumps(rules, ensure_ascii=False), encoding="utf-8")

    with respx.mock(assert_all_called=True) as mock:
        mock.get("https://tubitak.gov.tr/ok.pdf").mock(
            return_value=httpx.Response(200, content=doc_ok_bytes)
        )
        mock.get("https://tubitak.gov.tr/ch.pdf").mock(
            return_value=httpx.Response(200, content=b"MODIFIED-DOC")
        )
        mock.get("https://tubitak.gov.tr/redir.pdf").mock(
            return_value=httpx.Response(302, headers={"Location": "https://evil.example/x.pdf"})
        )

        report = watch_call_sources(packs_dir=dst_packs, cache_dir=tmp_path / "cache")

    statuses = {r["id"]: r["status"] for r in report["results"]}
    assert statuses == {"T01": "UNCHANGED", "T02": "CHANGED", "T03": "BLOCKED"}
    assert report["ok"] is False
    assert report["changed_count"] == 1
    assert report["blocked_count"] == 1


# ---------------------------------------------------------------------------
# 5. Runner Contract (validate_active_pack) & CLI Round-Trips
# ---------------------------------------------------------------------------


def test_validate_active_pack_contract_and_cli_commands(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ws_dir = tmp_path / "study-2209a"
    ws = Workspace.init_workspace(
        ws_dir,
        pack_id=TUBITAK_2209A_PACK_ID,
        locale="tr",
        title="Türkçe Akademik Kanıt Sistemi",
        pack_config={
            "budget": {"total_tl": 6000, "items": {"Sarf Malzemesi": 6000}},
        },
    )
    ws.save_catalog(_cohen_catalog())
    write_text_utf8(ws.outputs_dir / "tybs" / "tybs-application.md", _make_valid_tybs_md())

    # Direct runner contract check (exact keys required by team-gates-audit CG5)
    res = validate_active_pack(ws, stage="tybs")
    assert set(res.keys()) == {"ok", "pack_id", "errors", "warnings", "checks"}
    assert res["ok"] is True, res["errors"]
    assert res["pack_id"] == "tubitak-2209a"

    # Locale mismatch fails closed
    cfg = ws.load_config()
    cfg.locale = "en"
    ws.save_config(cfg)
    bad_locale = validate_active_pack(ws, stage="tybs")
    assert bad_locale["ok"] is False
    assert any("locale" in e.lower() for e in bad_locale["errors"])
    cfg.locale = "tr"
    ws.save_config(cfg)

    # CLI: ri pack list --json
    code, list_res = _run_cli_json(capsys, ["pack", "list", "--json"])
    assert code == int(ExitCode.OK)
    assert list_res["ok"] is True
    assert any(p["pack_id"] == "tubitak-2209a" for p in list_res["data"]["packs"])

    # CLI: ri pack validate tubitak-2209a --json
    code, val_res = _run_cli_json(capsys, ["pack", "validate", "tubitak-2209a", "--json"])
    assert code == int(ExitCode.OK)
    assert val_res["ok"] is True

    # CLI: ri pack enable tubitak-2209a --workspace ... --json
    code, en_res = _run_cli_json(
        capsys, ["pack", "enable", "tubitak-2209a", "--workspace", str(ws_dir), "--json"]
    )
    assert code == int(ExitCode.OK)
    assert en_res["data"]["active_pack"]["pack_id"] == "tubitak-2209a"

    # CLI: ri pack check --stage tybs --json (PASS)
    code, chk_ok = _run_cli_json(
        capsys, ["pack", "check", "--stage", "tybs", "--workspace", str(ws_dir), "--json"]
    )
    assert code == int(ExitCode.OK)
    assert chk_ok["ok"] is True

    # Inject banned brand in Başlık -> ri pack check returns GATE_BLOCKED (4)
    write_text_utf8(
        ws.outputs_dir / "tybs" / "tybs-application.md",
        _make_valid_tybs_md(title="ChatGPT ile Akademik Raporlama"),
    )
    code, chk_fail = _run_cli_json(
        capsys, ["pack", "check", "--stage", "tybs", "--workspace", str(ws_dir), "--json"]
    )
    assert code == int(ExitCode.GATE_BLOCKED)
    assert chk_fail["ok"] is False
    assert any("ChatGPT" in e["message"] for e in chk_fail["errors"])


def test_tybs_institution_alias_and_t07_empty_section_and_final_stage(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # 1. Institution alias resolves TÜİK (2024) <-> Türkiye İstatistik Kurumu. 2024.
    refs = (
        "1. Cohen, J. 1960. “A Coefficient of Agreement for Nominal Scales”, "
        "Educational and Psychological Measurement, 20 (1), 37–46. "
        "https://doi.org/10.1177/001316446002000104\n"
        "2. Türkiye İstatistik Kurumu. 2024. “Yükseköğretim İstatistikleri”, Ankara."
    )
    md = _make_valid_tybs_md(
        ref_line=refs,
        extra_body="Ulusal öğrenci verileri TÜİK (2024) veritabanından derlenmiştir.",
    )
    res_alias = validate_tybs_application(
        md_text=md,
        catalog=_cohen_catalog(),
        institution_aliases={"Türkiye İstatistik Kurumu": ["TÜİK"]},
        tybs_mode=True,
    )
    assert res_alias["ok"] is True, res_alias["errors"]

    # 2. Blank T07 template fails empty-section & placeholder checks
    blank_tpl = pack_root(TUBITAK_2209A_PACK_ID) / "templates" / "official-report-template.docx"
    blank_rep = validate_t07_report(blank_tpl)
    assert blank_rep["ok"] is False
    assert len(blank_rep["checks"]["empty_sections"]) >= 4

    # 3. CLI: ri pack check --stage final_report passes when valid T07 DOCX is present
    ws_dir = tmp_path / "final-ws"
    ws = Workspace.init_workspace(
        ws_dir,
        pack_id=TUBITAK_2209A_PACK_ID,
        locale="tr",
        title="T07 Sonuç Raporu Testi",
    )
    fixture_path = pack_root(TUBITAK_2209A_PACK_ID) / "fixtures" / "sample_report.py"
    spec = importlib.util.spec_from_file_location("tubitak_sample_report_2", fixture_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.build(broken=False, out=ws.outputs_dir / "final" / "sonuc-raporu.docx")

    code, fin_res = _run_cli_json(
        capsys,
        ["pack", "check", "--stage", "final_report", "--workspace", str(ws_dir), "--json"],
    )
    assert code == int(ExitCode.OK), fin_res
    assert fin_res["ok"] is True


# ---------------------------------------------------------------------------
# 5. V21-038: Toplam Summary Skip, Float Budget Tolerance, Strict T07 & Regex Guard
# ---------------------------------------------------------------------------


def test_v21_038_tubitak_toplam_float_budget_strict_t07_regex_and_ooxml_guard(
    tmp_path: Path,
) -> None:
    import zipfile

    from research_intel.packs.tubitak_2209a import validate_workspace_t07

    catalog = _cohen_catalog()

    # 1. Summary 'Toplam' row is NOT double-counted in work plan contribution sum
    wp_with_toplam = (
        "| 1-4 | İP1: Tasarım ve veri hazırlığı | Yürütücü | 60 kayıt — %40 |\n"
        "| 5-10 | İP2: Analiz ve doğrulama | Yürütücü, Ortak | F1 ≥ %90 — %60 |\n"
        "| **Toplam** | Genel Toplam | — | **%100** |"
    )
    res_toplam = validate_tybs_application(
        md_text=_make_valid_tybs_md(work_plan_rows=wp_with_toplam),
        catalog=catalog,
        budget={"total_tl": 300.3, "items": {"Sarf Malzemesi": 100.1, "Hizmet Alımı": 200.2}},
        tybs_mode=True,
    )
    assert res_toplam["ok"] is True, res_toplam["errors"]

    # 2. Negative budget item rejected cleanly
    res_neg = validate_tybs_application(
        md_text=_make_valid_tybs_md(),
        catalog=catalog,
        budget={"total_tl": 500.0, "items": {"Sarf Malzemesi": 600.0, "İndirim": -100.0}},
        tybs_mode=True,
    )
    assert res_neg["ok"] is False
    assert any("negatif" in e.lower() for e in res_neg["errors"])

    # 3. Invalid or oversized config regex in internal_id_patterns fails cleanly (no re.error crash)
    res_regex = validate_tybs_application(
        md_text=_make_valid_tybs_md(),
        catalog=catalog,
        internal_id_patterns=["[unclosed_regex(", "a" * 300],
        tybs_mode=True,
    )
    assert res_regex["ok"] is False
    assert any("Geçersiz yapılandırma regex" in e for e in res_regex["errors"])
    assert any("çok uzun" in e for e in res_regex["errors"])

    # 4. validate_workspace_t07(ws, strict=True) fails when final DOCX is missing (dead branch fix)
    ws_empty = Workspace.init_workspace(
        tmp_path / "t07-strict-ws",
        pack_id=TUBITAK_2209A_PACK_ID,
        locale="tr",
        title="Strict T07 Testi",
    )
    res_nonstrict = validate_workspace_t07(ws_empty, stage=None, strict=False)
    assert res_nonstrict["ok"] is True
    assert res_nonstrict["warnings"]

    res_strict = validate_workspace_t07(ws_empty, stage=None, strict=True)
    assert res_strict["ok"] is False
    assert any("bulunamadı" in e for e in res_strict["errors"])

    # 5. validate_t07_report rejects XXE DTD-injected OOXML DOCX before Document() (V21-017)
    xxe_docx = tmp_path / "xxe_report.docx"
    with zipfile.ZipFile(xxe_docx, "w") as zf:
        zf.writestr(
            "word/document.xml",
            '<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
            "<w:document/>",
        )
    with pytest.raises(ValueError, match="DTD|ENTITY"):
        validate_t07_report(xxe_docx, check_template_sha256=False)


# ---------------------------------------------------------------------------
# 6. R23-027: Subsection Aggregation, Brand-Ban Hardening, Decimal/Header-% WP,
#    Image-Safe Links, Word-Bounded Column Picker & Turkish Başlık T07 Heading
# ---------------------------------------------------------------------------


def test_r23_027_tubitak_subsection_aggregation_brand_ban_work_plan_and_images() -> None:
    catalog = _cohen_catalog()

    # 1. ### subsections aggregate into ## 2. Yöntem >= 350 chars; empty ### fails closed
    md_with_subsecs = _make_valid_tybs_md().replace(
        "## 2. Yöntem\n"
        "Araştırma tasarımı nicel karşılaştırmalı değerlendirme yaklaşımına dayanır (Cohen, 1960). "
        "Bağımsız değişken doğrulama yöntemi türü, bağımlı değişkenler ise kesinlik, duyarlılık "
        "ve F1 puanıdır. Örneklem rastgele tabakalı seçimle belirlenen 120 yayından oluşur. "
        "İstatistiksel analizlerde Wilson güven aralıkları, McNemar sınaması ve Holm düzeltmesi "
        "kullanılacak, tüm veriler gizlilik ve etik ilkeler doğrultusunda işlenecektir.",
        "## 2. Yöntem\n\n"
        "### 2.1 Araştırma Tasarımı ve Örneklem\n"
        "Araştırma tasarımı nicel karşılaştırmalı değerlendirme yaklaşımına dayanır (Cohen, 1960). "
        "Bağımsız değişken doğrulama yöntemi türü, bağımlı değişkenler ise kesinlik, duyarlılık "
        "ve F1 puanıdır. Örneklem rastgele tabakalı seçimle belirlenen 120 yayından oluşur.\n\n"
        "### 2.2 İstatistiksel Analiz\n"
        "İstatistiksel analizlerde Meta-analiz, Wilson güven aralıkları, McNemar sınaması ve "
        "Holm düzeltmesi kullanılacak, tüm veriler gizlilik ve etik ilkeler doğrultusunda "
        "işlenecektir. Meta-öğrenme ve Meta-veri standartları uygulanır.\n\n"
        "<!-- ChatGPT burada sadece gizli yazar notudur -->\n"
        "![Yöntem Akışı](outputs/figures/yontem-akisi.png)\n"
        "Bkz. [Bölüm 1](#11) ve [iletişim](mailto:ekip@uni.edu.tr).",
    )
    res_sub = validate_tybs_application(md_text=md_with_subsecs, catalog=catalog, tybs_mode=True)
    assert res_sub["ok"] is True, res_sub["errors"]

    # Empty ### subsections under ## 2. Yöntem MUST fail section_min_chars
    md_empty_sub = _make_valid_tybs_md().replace(
        "## 2. Yöntem\n"
        "Araştırma tasarımı nicel karşılaştırmalı değerlendirme yaklaşımına dayanır (Cohen, 1960). "
        "Bağımsız değişken doğrulama yöntemi türü, bağımlı değişkenler ise kesinlik, duyarlılık "
        "ve F1 puanıdır. Örneklem rastgele tabakalı seçimle belirlenen 120 yayından oluşur. "
        "İstatistiksel analizlerde Wilson güven aralıkları, McNemar sınaması ve Holm düzeltmesi "
        "kullanılacak, tüm veriler gizlilik ve etik ilkeler doğrultusunda işlenecektir.",
        "## 2. Yöntem\n\n### 2.1 Tasarım\n\n### 2.2 Analiz\n",
    )
    res_empty = validate_tybs_application(md_text=md_empty_sub, catalog=catalog, tybs_mode=True)
    assert res_empty["ok"] is False
    assert any("2. Yöntem" in e and "350" in e for e in res_empty["errors"])

    # 2. Case-insensitive brand ban catches lowercase "chatgpt", "openai", and "Meta Llama"
    res_lc_brand = validate_tybs_application(
        md_text=_make_valid_tybs_md(
            extra_body="Ön testte chatgpt ve openai arayüzleri ile Meta Llama denenecektir."
        ),
        catalog=catalog,
        tybs_mode=True,
    )
    assert res_lc_brand["ok"] is False
    joined_brand = "\n".join(res_lc_brand["errors"])
    assert "ChatGPT" in joined_brand
    assert "OpenAI" in joined_brand
    assert "Meta" in joined_brand

    # 3. Decimal % (12.5% + %37,5 + %50) and header-% column ("Katkı (%)") with "Kaynak" column
    md_decimal_wp = _make_valid_tybs_md(
        work_plan_rows=(
            "| 1-3 | İP1: Veri hazırlığı | Yürütücü | 120 kayıt — 12.5% |\n"
            "| 4-7 | İP2: Deneyler | Yürütücü | F1 ≥ %90 — %37,5 |\n"
            "| 8-10 | İP3: Arşivleme | Yürütücü | Kappa ≥ 0,80 — %50 |"
        )
    )
    res_dec = validate_tybs_application(md_text=md_decimal_wp, catalog=catalog, tybs_mode=True)
    assert res_dec["ok"] is True, res_dec["errors"]

    md_header_pct = _make_valid_tybs_md().replace(
        "| Proje Süresi (Ay) | Faaliyetler | Kim(ler) Tarafından Gerçekleştirileceği | "
        "Başarı Ölçütü ve Katkısı |\n"
        "| --- | --- | --- | --- |\n"
        "| 1-3 | İP1: Veri seti tasarımı ve protokol | Yürütücü | 120 kayıt — %30 |\n"
        "| 4-7 | İP2: Doğrulama deneyleri ve analiz | Yürütücü, Ortak | F1 ≥ %90 — %40 |\n"
        "| 8-10 | İP3: Değerlendirme ve açık arşivleme | Yürütücü, Danışman | Kappa ≥ 0,80 — %30 |",
        "| Kaynak | Proje Süresi (Ay) | Faaliyetler | Katkı (%) |\n"
        "| --- | --- | --- | --- |\n"
        "| 99 veri seti | 1-4 | İP1: Veri tasarımı | 30 |\n"
        "| 88 örnek | 5-8 | İP2: Analiz | 40 |\n"
        "| 77 kayıt | 9-10 | İP3: Arşivleme | 30 |",
    )
    res_hdr = validate_tybs_application(md_text=md_header_pct, catalog=catalog, tybs_mode=True)
    assert res_hdr["ok"] is True, res_hdr["errors"]


def test_r23_027_t07_turkish_baslik_style_and_numbered_kaynakca_docx(tmp_path: Path) -> None:
    from docx import Document
    from docx.enum.style import WD_STYLE_TYPE

    doc = Document()
    baslik1 = doc.styles.add_style("Başlık 1", WD_STYLE_TYPE.PARAGRAPH)
    doc.add_paragraph("Proje konusu hakkında kısa bilgi")
    doc.add_paragraph("Çalışmada doğrulama yöntemleri incelenmiştir (Cohen, 1960).")
    doc.add_paragraph("Rapor dönemlerinde yapılan çalışmalar")
    doc.add_paragraph("Veri seti ve analizler tamamlanmıştır.")
    doc.add_paragraph("Sonuç")
    doc.add_paragraph("Ölçülen doğruluk hedefleri karşılanmıştır.")
    doc.add_paragraph("Çıktılar")
    doc.add_paragraph("Açık veri seti yayımlanmıştır.")
    doc.add_paragraph("Proje ile ilgili harcama kalemleri")
    doc.add_paragraph("Harcamalar fatura ile belgelendirilmiştir.")
    doc.add_paragraph("6. Kaynakça", style=baslik1)
    doc.add_paragraph(
        "1. Cohen, J. (1960). A Coefficient of Agreement for Nominal Scales. "
        "Educational and Psychological Measurement, 20(1), 37-46. "
        "https://doi.org/10.1177/001316446002000104"
    )
    out = tmp_path / "turkish-baslik-t07.docx"
    doc.save(str(out))

    rep = validate_t07_report(out, check_template_sha256=False, catalog=_cohen_catalog())
    assert rep["ok"] is True, rep["errors"]
    assert rep["checks"]["reference_entries"] == 1


