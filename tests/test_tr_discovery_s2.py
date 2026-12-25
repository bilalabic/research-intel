"""100% offline mocked tests for Turkish academic discovery connectors & Semantic Scholar batch.

ZERO live network calls: every HTTP interaction uses ``respx.mock(assert_all_mocked=True)``
plus local temporary fixtures and injectable fake clocks/sleep functions.
"""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any

import httpx
import openpyxl
import pytest
import respx

from research_intel.audit.capability_gates import evaluate_gates
from research_intel.cli.app import main as cli_main
from research_intel.core.io_utils import sha256_file, write_json, write_text_utf8
from research_intel.core.provenance import load_events
from research_intel.core.workspace import Workspace
from research_intel.discovery import dergipark_oai, semantic_scholar, tr_dizin
from research_intel.discovery.dergipark_oai import (
    OaiPacer,
    harvest_dergipark_oai,
    import_dergipark_export,
    parse_oai_pmh_page,
)
from research_intel.discovery.http_client import AcademicHttpClient
from research_intel.discovery.semantic_scholar import (
    S2_PAPER_BATCH_URL,
    S2_PAPER_SEARCH_URL,
    S2Pacer,
    fetch_papers_batch,
    search_papers,
)
from research_intel.discovery.tr_dizin import (
    TRDIZIN_API_URL,
    TrDizinCircuitBreaker,
    TrDizinPacer,
    import_trdizin_export,
    search_trdizin,
)
from research_intel.discovery.yok_hitl import (
    build_yok_search_plan,
    harvest_institutional_oai,
    import_yok_thesis,
)
from research_intel.schemas import CliEnvelope, EvidenceTier, ExitCode


class _FakeClock:
    """Deterministic fake monotonic clock + sleep spy for fast zero-delay pacing tests."""

    def __init__(self, start: float = 100.0) -> None:
        self.now = start
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def _make_workspace(tmp_path: Path, name: str = "tr-disc-ws") -> Workspace:
    return Workspace.init_workspace(
        tmp_path / name,
        pack_id="tubitak-2209a",
        locale="tr",
        title="Türkçe Akademik Keşif Test Projesi",
    )


def _run_cli_json(
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
) -> tuple[int, dict[str, Any], str]:
    code = cli_main(argv)
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    CliEnvelope.model_validate(payload)
    return code, payload, captured.err


def _trdizin_es_response() -> dict[str, Any]:
    return {
        "hits": {
            "total": {"value": 2},
            "hits": [
                {
                    "_id": "998877",
                    "_source": {
                        "id": 998877,
                        "publicationYear": 2024,
                        "doi": "10.17341/gazimmfd.1234567",
                        "publicationType": "RESEARCH_ARTICLE",
                        "language": "TUR",
                        "journal": {
                            "name": (
                                "Gazi Üniversitesi Mühendislik Mimarlık Fakültesi Dergisi"
                            )
                        },
                        "volume": "39",
                        "issue": "2",
                        "beginPage": "451",
                        "endPage": "466",
                        "authors": [
                            {"inOrderName": "Ayşe Yılmaz"},
                            {"firstName": "Mehmet", "lastName": "Öztürk"},
                        ],
                        "abstracts": [
                            {
                                "language": "TUR",
                                "title": "Türkçe Tıbbi Metinlerde İsim Varlık Tanıma",
                                "abstract": (
                                    "Bu çalışma klinik raporlarda Türkçe İVT başarımını inceler."
                                ),
                            },
                            {
                                "language": "ENG",
                                "title": "Named Entity Recognition in Turkish Medical Texts",
                                "abstract": (
                                    "This study evaluates Turkish clinical NER performance."
                                ),
                            },
                        ],
                    },
                },
                {
                    "_id": "998878",
                    "_source": {
                        "id": 998878,
                        "publicationYear": 2023,
                        "publicationType": "PROCEEDINGS",
                        "language": "TUR",
                        "journalName": "Sinyal İşleme ve İletişim Uygulamaları Kurultayı",
                        "authors": [{"name": "Fatma Şahin"}],
                        "title": "Akademik İncelemelerde Özetsiz Bildiri Örneği",
                    },
                },
            ],
        }
    }


OAI_PAGE_1_XML = """<?xml version="1.0" encoding="UTF-8"?>
<OAI-PMH xmlns="http://www.openarchives.org/OAI/2.0/">
  <responseDate>2026-12-15T10:00:00Z</responseDate>
  <request verb="ListRecords" metadataPrefix="oai_dc">https://dergipark.org.tr/api/public/oai/jcs</request>
  <ListRecords>
    <record>
      <header>
        <identifier>oai:dergipark.org.tr:jcs/101</identifier>
        <datestamp>2024-05-10</datestamp>
      </header>
      <metadata>
        <oai_dc:dc xmlns:oai_dc="http://www.openarchives.org/OAI/2.0/oai_dc/"
                   xmlns:dc="http://purl.org/dc/elements/1.1/">
          <dc:title>Açık Erişimli Dergilerde Bilimsel İnceleme</dc:title>
          <dc:creator>Çelik, Zeynep</dc:creator>
          <dc:creator>Kaya, Ali</dc:creator>
          <dc:date>2024-05-10</dc:date>
          <dc:identifier>https://dergipark.org.tr/tr/pub/jcs/issue/10/101</dc:identifier>
          <dc:identifier>https://doi.org/10.5555/dp.2024.101</dc:identifier>
          <dc:description>Bu makalede açık erişim veri kalitesi incelenmektedir.</dc:description>
          <dc:source>Journal of Computational Studies</dc:source>
          <dc:language>tur</dc:language>
          <dc:type>info:eu-repo/semantics/article</dc:type>
          <dc:rights>CC BY 4.0</dc:rights>
        </oai_dc:dc>
      </metadata>
    </record>
    <record>
      <header status="deleted">
        <identifier>oai:dergipark.org.tr:jcs/102</identifier>
        <datestamp>2024-05-11</datestamp>
      </header>
    </record>
    <record>
      <header>
        <identifier>oai:dergipark.org.tr:jcs/103</identifier>
        <datestamp>2024-06-01</datestamp>
      </header>
      <metadata>
        <oai_dc:dc xmlns:oai_dc="http://www.openarchives.org/OAI/2.0/oai_dc/"
                   xmlns:dc="http://purl.org/dc/elements/1.1/">
          <dc:title>Özet İçermeyen Kısa Araştırma Notu</dc:title>
          <dc:creator>Demir, Hasan</dc:creator>
          <dc:date>2024</dc:date>
          <dc:identifier>https://dergipark.org.tr/tr/pub/jcs/issue/10/103</dc:identifier>
          <dc:source>Journal of Computational Studies</dc:source>
          <dc:language>tr</dc:language>
        </oai_dc:dc>
      </metadata>
    </record>
    <resumptionToken>tok-page-2</resumptionToken>
  </ListRecords>
</OAI-PMH>
"""

OAI_PAGE_2_XML = """<?xml version="1.0" encoding="UTF-8"?>
<OAI-PMH xmlns="http://www.openarchives.org/OAI/2.0/">
  <ListRecords>
    <record>
      <header>
        <identifier>oai:dergipark.org.tr:jcs/104</identifier>
        <datestamp>2024-07-01</datestamp>
      </header>
      <metadata>
        <oai_dc:dc xmlns:oai_dc="http://www.openarchives.org/OAI/2.0/oai_dc/"
                   xmlns:dc="http://purl.org/dc/elements/1.1/">
          <dc:title>İkinci Sayfa Makalesi</dc:title>
          <dc:creator>Arslan, Deniz</dc:creator>
          <dc:date>2024-07-01</dc:date>
          <dc:identifier>10.5555/dp.2024.104</dc:identifier>
          <dc:description>İkinci sayfadan hasat edilen özet metni.</dc:description>
          <dc:source>Journal of Computational Studies</dc:source>
          <dc:language>tur</dc:language>
        </oai_dc:dc>
      </metadata>
    </record>
    <resumptionToken>tok-page-3</resumptionToken>
  </ListRecords>
</OAI-PMH>
"""

HARMAN_OAI_XML = """<?xml version="1.0" encoding="UTF-8"?>
<OAI-PMH xmlns="http://www.openarchives.org/OAI/2.0/">
  <ListRecords>
    <record>
      <header>
        <identifier>oai:acikerisim.itu.edu.tr:11527/9001</identifier>
        <datestamp>2025-02-15</datestamp>
      </header>
      <metadata>
        <oai_dc:dc xmlns:oai_dc="http://www.openarchives.org/OAI/2.0/oai_dc/"
                   xmlns:dc="http://purl.org/dc/elements/1.1/">
          <dc:title>Kurumsal Arşiv Açık Erişim Yüksek Lisans Tezi</dc:title>
          <dc:creator>Yıldız, Ece</dc:creator>
          <dc:date>2025</dc:date>
          <dc:identifier>https://acikerisim.itu.edu.tr/handle/11527/9001</dc:identifier>
          <dc:description>Kurumsal açık erişim deposundan OAI-PMH ile alınan özet.</dc:description>
          <dc:publisher>İstanbul Teknik Üniversitesi</dc:publisher>
          <dc:type>masterThesis</dc:type>
          <dc:language>tur</dc:language>
        </oai_dc:dc>
      </metadata>
    </record>
  </ListRecords>
</OAI-PMH>
"""


# ---------------------------------------------------------------------------
# 1. TR Dizin JSON Search, Pacing, Circuit-Breaker & Offline CSV/XLSX Import
# ---------------------------------------------------------------------------


def test_trdizin_json_search_caching_and_strict_pacing(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Enforce >= 2.0s pacing floor strictly
    with pytest.raises(ValueError, match=">= 2.0s"):
        TrDizinPacer(min_interval_sec=1.5)

    ws = _make_workspace(tmp_path, "trdizin-ws")
    fc = _FakeClock()
    pacer = TrDizinPacer(min_interval_sec=2.0, clock=fc.clock, sleep_fn=fc.sleep)
    breaker = TrDizinCircuitBreaker(clock=fc.clock)

    with respx.mock(assert_all_mocked=True) as mock:
        route = mock.get(TRDIZIN_API_URL).mock(
            return_value=httpx.Response(200, json=_trdizin_es_response())
        )

        # First live query -> hits endpoint, saves canonical cache, saves to catalog
        res1 = search_trdizin(
            "Türkçe tıbbi metin",
            limit=10,
            ws=ws,
            save=True,
            pacer=pacer,
            breaker=breaker,
        )
        assert res1.ok and res1.exit_code == ExitCode.OK
        assert not res1.from_cache
        assert res1.total_hits == 2
        assert len(res1.records) == 2
        assert res1.saved_count == 2
        assert route.call_count == 1
        assert fc.sleeps == []  # First live request does not sleep

        r_abs, r_no_abs = res1.records
        assert r_abs.identifiers.trdizin_id == "998877"
        assert r_abs.identifiers.doi == "10.17341/gazimmfd.1234567"
        assert r_abs.evidence_tier == EvidenceTier.L2_ABSTRACT_ONLY
        assert r_abs.csl.title == "Türkçe Tıbbi Metinlerde İsim Varlık Tanıma"
        assert r_abs.csl.page == "451-466"
        assert r_no_abs.identifiers.trdizin_id == "998878"
        assert r_no_abs.evidence_tier == EvidenceTier.L3_METADATA_CITED

        # Repeat identical query -> pure disk cache hit (0 extra HTTP calls, 0 sleep)
        res2 = search_trdizin(
            "Türkçe tıbbi metin",
            limit=10,
            ws=ws,
            save=False,
            pacer=pacer,
            breaker=breaker,
        )
        assert res2.ok and res2.from_cache
        assert route.call_count == 1
        assert fc.sleeps == []

        # Second distinct query -> enforces >= 2.0s sleep
        res3 = search_trdizin(
            "klinik yapay zeka",
            limit=5,
            ws=ws,
            save=False,
            pacer=pacer,
            breaker=breaker,
        )
        assert res3.ok and not res3.from_cache
        assert route.call_count == 2
        assert len(fc.sleeps) == 1
        assert fc.sleeps[0] >= 2.0

        # Verify CLI round-trip hits cache cleanly
        monkeypatch.setattr(tr_dizin, "_DEFAULT_PACER", pacer)
        monkeypatch.setattr(tr_dizin, "_DEFAULT_BREAKER", breaker)
        code, env, _ = _run_cli_json(
            capsys,
            [
                "tr-discover",
                "trdizin",
                "Türkçe tıbbi metin",
                "--limit",
                "10",
                "--workspace",
                str(ws.root),
                "--json",
            ],
        )
        assert code == int(ExitCode.OK)
        assert env["ok"] is True
        assert env["data"]["from_cache"] is True
        assert env["data"]["count"] == 2
        assert route.call_count == 2

    # Verify catalog and provenance persistence
    catalog = ws.load_catalog()
    assert len(catalog.sources) == 2
    events = load_events(ws)
    assert any(ev.tool_name == "ri tr-discover trdizin" for ev in events)


@pytest.mark.parametrize("status_code", [429, 403])
def test_trdizin_circuit_breaker_opens_immediately_on_429_and_403(
    status_code: int,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = _make_workspace(tmp_path, f"breaker-{status_code}")
    fc = _FakeClock()
    pacer = TrDizinPacer(min_interval_sec=2.0, clock=fc.clock, sleep_fn=fc.sleep)
    breaker = TrDizinCircuitBreaker(cooldown_sec=300.0, clock=fc.clock)
    monkeypatch.setattr(tr_dizin, "_DEFAULT_PACER", pacer)
    monkeypatch.setattr(tr_dizin, "_DEFAULT_BREAKER", breaker)

    with respx.mock(assert_all_mocked=True) as mock:
        route = mock.get(TRDIZIN_API_URL).mock(
            return_value=httpx.Response(status_code, text="Rate limited or blocked")
        )

        # Call 1 via CLI -> trips breaker IMMEDIATELY with zero retry storm, exit 3
        code1, env1, _ = _run_cli_json(
            capsys,
            [
                "tr-discover",
                "trdizin",
                "biyomedikal",
                "--workspace",
                str(ws.root),
                "--json",
            ],
        )
        assert code1 == int(ExitCode.TRANSIENT_ERROR)
        assert env1["ok"] is False
        assert env1["data"]["circuit_open"] is True
        assert route.call_count == 1  # Strictly NO retry on 403/429!
        assert breaker.is_open is True
        assert env1["errors"][0]["code"] == "TRDIZIN_CIRCUIT_OPEN"
        remediation = env1["errors"][0]["remediation"] or ""
        assert "trdizin-import" in remediation
        assert "CSV" in remediation or "XLSX" in remediation

        # Call 2 while breaker is open -> fail-closed with ZERO network calls!
        res2 = search_trdizin(
            "ikinci sorgu",
            ws=ws,
            pacer=pacer,
            breaker=breaker,
        )
        assert not res2.ok
        assert res2.exit_code == ExitCode.TRANSIENT_ERROR
        assert res2.circuit_open is True
        assert route.call_count == 1  # Still 1: breaker prevented live network hit!


def test_trdizin_offline_csv_and_xlsx_import(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ws = _make_workspace(tmp_path, "trdizin-import-ws")

    # 1) Semicolon-delimited UTF-8 CSV with Turkish headers
    csv_path = tmp_path / "trdizin_export.csv"
    csv_content = (
        "\ufeffTR Dizin ID;Başlık;Yazarlar;Yayın Yılı;Dergi Adı;Cilt;Sayı;"
        "Başlangıç Sayfası;Bitiş Sayfası;DOI;Öz;Dil\n"
        "55101;İstatistiksel Öğrenme Yöntemleri;Kara, Emine; Çetin, Murat;2024;"
        "Türk Bilgisayar Dergisi;12;3;15;29;10.5555/trd.55101;"
        "Makalede çapraz doğrulama karşılaştırılmıştır.;TUR\n"
        "55102;Özetsiz Basılı Dergi Kaydı;Yalçın, Burak;2022;"
        "Mühendislik Bülteni;8;1;40;48;;;TUR\n"
    )
    csv_path.write_text(csv_content, encoding="utf-8", newline="\n")

    code_csv, env_csv, _ = _run_cli_json(
        capsys,
        [
            "tr-discover",
            "trdizin-import",
            "--input",
            str(csv_path),
            "--save",
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert code_csv == int(ExitCode.OK)
    assert env_csv["ok"] is True
    assert env_csv["data"]["format"] == "csv"
    assert env_csv["data"]["imported_count"] == 2
    assert env_csv["data"]["saved_count"] == 2
    recs_csv = env_csv["data"]["records"]
    assert recs_csv[0]["identifiers"]["trdizin_id"] == "55101"
    assert recs_csv[0]["evidence_tier"] == "UNVERIFIED_BLOCKED"
    assert recs_csv[0]["lifecycle_status"] == "candidate"
    assert recs_csv[1]["identifiers"]["trdizin_id"] == "55102"
    assert recs_csv[1]["evidence_tier"] == "UNVERIFIED_BLOCKED"
    assert recs_csv[1]["lifecycle_status"] == "candidate"
    assert recs_csv[1]["user_attestation"] is not None

    # 2) Excel (.xlsx) export generated offline via openpyxl
    xlsx_path = tmp_path / "trdizin_export.xlsx"
    wb = openpyxl.Workbook()
    sheet = wb.active
    assert sheet is not None
    sheet.append(["ID", "Title", "Authors", "Year", "Journal", "DOI", "Abstract", "Language"])
    sheet.append(
        [
            "55201",
            "Enerji Verimliliği Optimizasyonu",
            "Aydın, Selin; Koç, Tarık",
            2025,
            "Enerji Teknolojileri Dergisi",
            "10.5555/trd.55201",
            "Isıl sistemlerde çok amaçlı optimizasyon analizi.",
            "TR",
        ]
    )
    wb.save(xlsx_path)
    wb.close()

    imp_xlsx = import_trdizin_export(xlsx_path, ws=ws, save=True)
    assert imp_xlsx.detected_format == "xlsx"
    assert len(imp_xlsx.records) == 1
    assert imp_xlsx.saved_count == 1
    assert imp_xlsx.records[0].identifiers.trdizin_id == "55201"
    assert imp_xlsx.records[0].identifiers.doi == "10.5555/trd.55201"
    assert imp_xlsx.records[0].evidence_tier == EvidenceTier.L2_ABSTRACT_ONLY

    catalog = ws.load_catalog()
    assert len(catalog.sources) == 3

    # Unsupported file extension -> USAGE_ERROR
    bad_path = tmp_path / "bad.txt"
    write_text_utf8(bad_path, "not csv")
    code_bad, env_bad, _ = _run_cli_json(
        capsys,
        ["tr-discover", "trdizin-import", "--input", str(bad_path), "--json"],
    )
    assert code_bad == int(ExitCode.USAGE_ERROR)
    assert env_bad["ok"] is False


# ---------------------------------------------------------------------------
# 2. DergiPark OAI-PMH Harvester, Zero HTML Scraping, XXE & BibTeX/RIS Import
# ---------------------------------------------------------------------------


def test_dergipark_oai_pmh_resumption_token_max_pages_and_caching(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(ValueError, match="between 1.0s and 3.0s"):
        OaiPacer(min_interval_sec=0.5)

    ws = _make_workspace(tmp_path, "dp-oai-ws")
    fc = _FakeClock()
    pacer = OaiPacer(min_interval_sec=1.5, clock=fc.clock, sleep_fn=fc.sleep)
    base_url = "https://dergipark.org.tr/api/public/oai/jcs"

    def _oai_router(request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        assert params.get("verb") == "ListRecords"
        if "resumptionToken" not in params:
            assert params.get("metadataPrefix") == "oai_dc"
            assert params.get("from") == "2024-01-01"
            return httpx.Response(
                200,
                text=OAI_PAGE_1_XML,
                headers={"Content-Type": "application/xml; charset=utf-8"},
            )
        # OAI-PMH v2.0 exclusive argument rule: metadataPrefix/from MUST NOT accompany token
        assert params == {"verb": "ListRecords", "resumptionToken": "tok-page-2"}
        return httpx.Response(
            200,
            text=OAI_PAGE_2_XML,
            headers={"Content-Type": "application/xml; charset=utf-8"},
        )

    with respx.mock(assert_all_mocked=True) as mock:
        route = mock.get(base_url).mock(side_effect=_oai_router)

        with AcademicHttpClient(cache_dir=ws.cache_dir, sleep_fn=fc.sleep) as http:
            res = harvest_dergipark_oai(
                base_url,
                from_date="2024-01-01",
                max_pages=2,
                ws=ws,
                save=True,
                http=http,
                pacer=pacer,
            )

        assert res.ok and res.exit_code == ExitCode.OK
        assert route.call_count == 2
        assert res.pages_fetched == 2
        assert res.deleted_skipped == 1
        assert res.truncated is True
        assert res.next_resumption_token == "tok-page-3"
        assert len(res.records) == 3
        assert res.saved_count == 3
        assert fc.sleeps == [1.5]  # Polite 1.5s sleep between page 1 and page 2

        by_oai = {r.identifiers.dergipark_oai_id: r for r in res.records}
        r101 = by_oai["oai:dergipark.org.tr:jcs/101"]
        r103 = by_oai["oai:dergipark.org.tr:jcs/103"]
        r104 = by_oai["oai:dergipark.org.tr:jcs/104"]

        assert r101.identifiers.doi == "10.5555/dp.2024.101"
        assert r101.evidence_tier == EvidenceTier.L2_ABSTRACT_ONLY
        assert r101.csl.container_title == "Journal of Computational Studies"
        assert r103.evidence_tier == EvidenceTier.L3_METADATA_CITED
        assert r103.csl.abstract is None
        assert r104.identifiers.doi == "10.5555/dp.2024.104"
        assert r104.evidence_tier == EvidenceTier.L2_ABSTRACT_ONLY

        # CLI repeat hits disk cache (0 additional HTTP calls!)
        monkeypatch.setattr(dergipark_oai.time, "sleep", fc.sleep)
        code, env, _ = _run_cli_json(
            capsys,
            [
                "tr-discover",
                "dergipark-oai",
                "--base-url",
                base_url,
                "--from-date",
                "2024-01-01",
                "--max-pages",
                "2",
                "--workspace",
                str(ws.root),
                "--json",
            ],
        )
        assert code == int(ExitCode.OK)
        assert env["ok"] is True
        assert env["data"]["cache_hits"] == 2
        assert env["data"]["count"] == 3
        assert route.call_count == 2  # Pure cache hit!


def test_dergipark_oai_zero_html_scraping_and_xxe_safety(
    tmp_path: Path,
) -> None:
    ws = _make_workspace(tmp_path, "dp-security-ws")
    fc = _FakeClock()
    pacer = OaiPacer(min_interval_sec=1.0, clock=fc.clock, sleep_fn=fc.sleep)
    html_url = "https://dergipark.org.tr/tr/pub/jcs/issue/10/101"

    with respx.mock(assert_all_mocked=True) as mock:
        mock.get(html_url).mock(
            return_value=httpx.Response(
                200,
                text="<!DOCTYPE html><html><body><h1>Article Page</h1></body></html>",
                headers={"Content-Type": "text/html; charset=utf-8"},
            )
        )
        with AcademicHttpClient(cache_dir=ws.cache_dir, sleep_fn=fc.sleep, use_cache=False) as http:
            res = harvest_dergipark_oai(html_url, max_pages=1, ws=ws, http=http, pacer=pacer)
        assert not res.ok
        assert res.exit_code == ExitCode.USAGE_ERROR
        assert res.errors[0].code == "HTML_SCRAPING_FORBIDDEN"

    # Also verify HTML body disguised as text/xml is rejected
    with pytest.raises(ValueError, match="HTML scraping is strictly forbidden"):
        parse_oai_pmh_page("<html><body>Disguised HTML</body></html>")

    # Verify XXE entity injection cannot read local files or expand external entities
    secret_file = tmp_path / "xxe_secret.txt"
    secret_file.write_text("TOP_SECRET_XXE_LEAK_MARKER", encoding="utf-8")
    xxe_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE OAI-PMH [
  <!ENTITY xxe SYSTEM "{secret_file.as_uri()}">
]>
<OAI-PMH xmlns="http://www.openarchives.org/OAI/2.0/">
  <ListRecords>
    <record>
      <header><identifier>oai:dergipark.org.tr:sec/1</identifier></header>
      <metadata>
        <oai_dc:dc xmlns:oai_dc="http://www.openarchives.org/OAI/2.0/oai_dc/"
                   xmlns:dc="http://purl.org/dc/elements/1.1/">
          <dc:title>Safe Title &xxe;</dc:title>
          <dc:creator>Güven, Can</dc:creator>
          <dc:date>2025</dc:date>
        </oai_dc:dc>
      </metadata>
    </record>
  </ListRecords>
</OAI-PMH>
"""
    recs, _, _, _ = parse_oai_pmh_page(xxe_xml)
    assert len(recs) == 1
    assert "TOP_SECRET_XXE_LEAK_MARKER" not in recs[0].csl.title


def test_dergipark_manual_bibtex_and_ris_importer(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path, "dp-export-ws")

    bib_text = """@article{yilmaz2024dp,
  title = {DergiPark Manuel BibTeX Makalesi},
  author = {Yılmaz, Kemal and Arı, Seda},
  journal = {Anadolu Bilim Dergisi},
  year = {2024},
  volume = {9},
  number = {1},
  pages = {10-22},
  doi = {10.5555/dp.bib.2024},
  url = {https://dergipark.org.tr/tr/pub/abd/issue/12/456},
  abstract = {Manuel dışa aktarılan özet bilgisi.}
}
"""
    ris_text = (
        "TY  - JOUR\n"
        "TI  - DergiPark Manuel RIS Makalesi\n"
        "AU  - Özer, Deniz\n"
        "PY  - 2023\n"
        "JO  - Fen Bilimleri Dergisi\n"
        "UR  - https://dergipark.org.tr/tr/pub/fbd/issue/7/889\n"
        "ER  -\n"
    )
    res_bib = import_dergipark_export(raw_text=bib_text, ws=ws, save=True)
    assert res_bib.detected_format == "bibtex"
    assert len(res_bib.records) == 1
    assert res_bib.records[0].evidence_tier == EvidenceTier.L2_ABSTRACT_ONLY
    assert res_bib.records[0].identifiers.dergipark_oai_id == "oai:dergipark.org.tr:abd/456"

    res_ris = import_dergipark_export(raw_text=ris_text, ws=ws, save=True)
    assert res_ris.detected_format == "ris"
    assert len(res_ris.records) == 1
    assert res_ris.records[0].evidence_tier == EvidenceTier.L3_METADATA_CITED
    assert res_ris.records[0].user_attestation is not None
    assert res_ris.records[0].identifiers.dergipark_oai_id == "oai:dergipark.org.tr:fbd/889"
    assert len(ws.load_catalog().sources) == 2


# ---------------------------------------------------------------------------
# 3. YÖK Ulusal Tez Merkezi Strict HITL & Institutional OAI-PMH / Harman
# ---------------------------------------------------------------------------


def test_yok_hitl_search_plan_and_cli_outputs(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    plan = build_yok_search_plan(
        "derin öğrenme",
        ["tıbbi görüntüleme", "deep learning"],
        year_from=2020,
        thesis_types=("master", "phd"),
    )
    assert plan["policy"] == "HITL_ONLY_NO_SCRAPING"
    assert plan["adr_ref"] == "ADR-010"
    assert plan["bilingual_queries"]["tr_primary"] == "derin öğrenme"
    assert plan["bilingual_queries"]["tr_ascii_folded"] == "derin ogrenme"
    assert "deep learning" in plan["bilingual_queries"]["en_secondary"]
    assert len(plan["hitl_checklist"]) >= 5
    assert "thesis_no" in plan["metadata_template"]

    out_md = tmp_path / "yok-plan.md"
    code_md, env_md, _ = _run_cli_json(
        capsys,
        [
            "tr-discover",
            "yok-plan",
            "derin öğrenme",
            "--keywords",
            "tıbbi görüntüleme,deep learning",
            "--year-from",
            "2020",
            "--out",
            str(out_md),
            "--json",
        ],
    )
    assert code_md == int(ExitCode.OK)
    assert env_md["ok"] is True
    assert out_md.is_file()
    md_text = out_md.read_text(encoding="utf-8")
    assert "HITL_ONLY_NO_SCRAPING" in md_text
    assert "derin öğrenme" in md_text

    out_json = tmp_path / "yok-plan.json"
    code_js, _, _ = _run_cli_json(
        capsys,
        ["tr-discover", "yok-plan", "doğal dil işleme", "--out", str(out_json), "--json"],
    )
    assert code_js == int(ExitCode.OK)
    assert json.loads(out_json.read_text(encoding="utf-8"))["policy"] == "HITL_ONLY_NO_SCRAPING"


def test_yok_import_with_and_without_pdf_sha256_and_cli(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = _make_workspace(tmp_path, "yok-hitl-ws")

    # Case A: Metadata only (no local PDF yet) -> L3_METADATA_CITED + UserAttestation
    res_no_pdf = import_yok_thesis(
        ws,
        thesis_no="785432",
        title="Türkçe Akademik Metinlerde Sınıflandırma",
        author="Korkmaz, Elif",
        year=2023,
        university="Orta Doğu Teknik Üniversitesi",
        advisor="Prof. Dr. Ahmet Demir",
        thesis_type="master",
        pdf_path=None,
        abstract="Kısıtlı erişimli tez özeti.",
    )
    assert res_no_pdf.saved is True
    assert res_no_pdf.pdf_verified is False
    assert res_no_pdf.evidence_tier == EvidenceTier.L3_METADATA_CITED
    assert res_no_pdf.record.identifiers.yok_thesis_no == "785432"
    assert res_no_pdf.record.user_attestation is not None
    assert res_no_pdf.record.user_attestation.reason == "yok_thesis_awaiting_pdf"
    assert res_no_pdf.record.files.pdf_sha256 is None
    assert res_no_pdf.provenance_event_id is not None

    # Case B: Local downloaded PDF present -> SHA-256 verified -> L1_FULLTEXT_SPAN
    pdf_file = ws.pdfs_dir / "yok-812345.pdf"
    pdf_file.write_bytes(b"%PDF-1.4\n% YOK authorized thesis fixture\n%%EOF\n")
    expected_sha = sha256_file(pdf_file)

    meta_file = tmp_path / "yok_thesis_phd.json"
    write_json(
        meta_file,
        {
            "thesis_no": "812345",
            "title": "Kanıta Dayalı Literatür Sentezi İçin Yeni Bir Çerçeve",
            "author": "Şimşek, Emre",
            "year": 2025,
            "university": "İstanbul Teknik Üniversitesi",
            "advisor": "Doç. Dr. Leyla Aydın",
            "thesis_type": "phd",
            "pdf_path": "sources/pdfs/yok-812345.pdf",
            "abstract": "Doktora tezi tam metin PDF ile doğrulanmıştır.",
        },
    )

    code_imp, env_imp, _ = _run_cli_json(
        capsys,
        [
            "tr-discover",
            "yok-import",
            "--input",
            str(meta_file),
            "--save",
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert code_imp == int(ExitCode.OK)
    assert env_imp["ok"] is True
    assert env_imp["data"]["imported_count"] == 1
    assert env_imp["data"]["saved_count"] == 1
    assert env_imp["data"]["pdf_verified_count"] == 1
    rec_phd = env_imp["data"]["records"][0]
    assert rec_phd["identifiers"]["yok_thesis_no"] == "812345"
    assert rec_phd["evidence_tier"] == "L1_FULLTEXT_SPAN"
    assert rec_phd["files"]["pdf_sha256"] == expected_sha
    assert rec_phd["files"]["local_pdf_path"] == "sources/pdfs/yok-812345.pdf"
    assert rec_phd["user_attestation"] is not None

    # Case C: CLI --stdin import (dry-run without --save)
    stdin_payload = json.dumps(
        {
            "thesis_no": "900111",
            "title": "Stdin İle Aktarılan Tez",
            "author": "Acar, Mert",
            "year": 2024,
            "university": "Ankara Üniversitesi",
            "thesis_type": "master",
        }
    )
    monkeypatch.setattr("sys.stdin", io.StringIO(stdin_payload))
    code_stdin, env_stdin, _ = _run_cli_json(
        capsys,
        ["tr-discover", "yok-import", "--stdin", "--workspace", str(ws.root), "--json"],
    )
    assert code_stdin == int(ExitCode.OK)
    assert env_stdin["data"]["imported_count"] == 1
    assert env_stdin["data"]["saved_count"] == 0

    # Verify catalog has the 2 saved theses, provenance is scrubbed, and CG2 passes!
    catalog = ws.load_catalog()
    assert len(catalog.sources) == 2
    events = load_events(ws)
    assert len([e for e in events if e.tool_name == "ri tr-discover yok-import"]) >= 2
    cg2_res = evaluate_gates(ws, gates=["CG2_SOURCES_VERIFIED"])
    assert cg2_res["gates"]["CG2_SOURCES_VERIFIED"]["ok"] is True

    # Missing PDF path MUST fail closed with USAGE_ERROR
    bad_meta = tmp_path / "yok_missing_pdf.json"
    write_json(
        bad_meta,
        {
            "thesis_no": "900222",
            "title": "Eksik PDF Tezi",
            "author": "Demir, Can",
            "year": 2024,
            "university": "Ege Üniversitesi",
            "pdf_path": "sources/pdfs/does-not-exist.pdf",
        },
    )
    code_miss, env_miss, _ = _run_cli_json(
        capsys,
        [
            "tr-discover",
            "yok-import",
            "--input",
            str(bad_meta),
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert code_miss == int(ExitCode.USAGE_ERROR)
    assert env_miss["ok"] is False
    assert env_miss["errors"][0]["code"] == "YOK_IMPORT_ERROR"


def test_harman_institutional_oai_and_permanent_yok_ban(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = _make_workspace(tmp_path, "harman-ws")
    fc = _FakeClock()
    monkeypatch.setattr(dergipark_oai.time, "sleep", fc.sleep)

    # Permanent ADR-010 ban: tez.yok.gov.tr MUST fail closed with 0 network calls
    with respx.mock(assert_all_mocked=True):
        with pytest.raises(ValueError, match="permanently banned by ADR-010"):
            harvest_institutional_oai("https://tez.yok.gov.tr/UlusalTezMerkezi/oai")

        code_ban, env_ban, _ = _run_cli_json(
            capsys,
            [
                "tr-discover",
                "harman-oai",
                "--base-url",
                "https://tez.yok.gov.tr/UlusalTezMerkezi/",
                "--json",
            ],
        )
        assert code_ban == int(ExitCode.USAGE_ERROR)
        assert env_ban["ok"] is False
        assert env_ban["errors"][0]["code"] == "HARMAN_OAI_BLOCKED"

        # Non-HTTPS, loopback SSRF, and non-allowlisted domains MUST fail closed
        for forbidden in (
            "http://acikerisim.itu.edu.tr/oai/request",
            "https://localhost/oai/request",
            "https://127.0.0.1/oai/request",
            "https://untrusted.example.com/oai/request",
        ):
            with pytest.raises(ValueError):
                harvest_institutional_oai(forbidden)

    # Allowlisted open institutional OAI-PMH endpoint succeeds cleanly
    harman_url = "https://acikerisim.itu.edu.tr/oai/request"
    with respx.mock(assert_all_mocked=True) as mock:
        route = mock.get(harman_url).mock(
            return_value=httpx.Response(
                200,
                text=HARMAN_OAI_XML,
                headers={"Content-Type": "application/xml; charset=utf-8"},
            )
        )
        code_ok, env_ok, _ = _run_cli_json(
            capsys,
            [
                "tr-discover",
                "harman-oai",
                "--base-url",
                harman_url,
                "--max-pages",
                "2",
                "--save",
                "--workspace",
                str(ws.root),
                "--json",
            ],
        )
        assert code_ok == int(ExitCode.OK)
        assert env_ok["ok"] is True
        assert route.call_count == 1
        assert env_ok["data"]["authority"] == "harman_oai"
        assert env_ok["data"]["count"] == 1
        assert env_ok["data"]["saved_count"] == 1
        rec = env_ok["data"]["records"][0]
        assert rec["csl"]["type"] == "thesis"
        assert rec["evidence_tier"] == "UNVERIFIED_BLOCKED"
        assert rec["lifecycle_status"] == "candidate"
        assert "harman_oai" in rec["verification"]["sources_consulted"]


# ---------------------------------------------------------------------------
# 4. Semantic Scholar Batch Client, Chunking, Pacing & ZERO Secret Leakage
# ---------------------------------------------------------------------------


def _make_s2_paper(idx: int, *, with_abstract: bool = True) -> dict[str, Any]:
    return {
        "paperId": f"{idx:040x}",
        "corpusId": 100000 + idx,
        "externalIds": {
            "DOI": f"10.1000/s2.paper.{idx}",
            "ArXiv": f"2401.{idx:05d}",
            "PubMed": str(39000000 + idx),
            "PubMedCentral": str(1100000 + idx),
        },
        "url": f"https://www.semanticscholar.org/paper/{idx:040x}",
        "title": f"Semantic Scholar Batch Paper {idx}",
        "abstract": f"Abstract summary for paper {idx}." if with_abstract else None,
        "venue": "Journal of Machine Intelligence",
        "year": 2024,
        "citationCount": 42 + idx,
        "isOpenAccess": True,
        "openAccessPdf": {"url": f"https://oa.example.org/paper_{idx}.pdf"},
        "publicationTypes": ["JournalArticle"],
        "authors": [{"name": f"Alice Researcher{idx}"}],
        "journal": {"name": "Journal of Machine Intelligence", "volume": "7", "pages": "1-12"},
    }


def test_semantic_scholar_batch_chunking_pacing_and_zero_secret_leak(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ws = _make_workspace(tmp_path, "s2-secret-ws")
    secret_v1 = "s2-supersecret-apikey-alpha-987654321"
    secret_v2 = "s2-supersecret-apikey-beta-123456789"
    monkeypatch.setenv("S2_API_KEY", secret_v1)

    fc = _FakeClock()
    pacer = S2Pacer(min_interval_sec=1.0, clock=fc.clock, sleep_fn=fc.sleep)

    # 502 IDs -> MUST split into 2 POST /paper/batch chunks (500 + 2), 1 req/s paced
    input_ids = [f"10.1000/s2.paper.{i}" for i in range(1, 503)]
    chunk_sizes_seen: list[int] = []

    def _batch_handler(request: httpx.Request) -> httpx.Response:
        # Secret MUST be in x-api-key header ONLY, NEVER in URL query string!
        assert request.headers.get("x-api-key") == secret_v1
        assert secret_v1 not in str(request.url)
        assert "api_key" not in str(request.url).lower()
        body = json.loads(request.content.decode("utf-8"))
        ids_in_req: list[str] = body["ids"]
        chunk_sizes_seen.append(len(ids_in_req))

        out: list[dict[str, Any] | None] = []
        for idx, pid in enumerate(ids_in_req):
            if pid == "DOI:10.1000/s2.paper.502":
                out.append(None)  # Unresolved ID returns null in S2 batch API
            else:
                num = int(pid.rsplit(".", 1)[-1])
                out.append(_make_s2_paper(num, with_abstract=(idx % 2 == 0)))
        return httpx.Response(200, json=out)

    with respx.mock(assert_all_mocked=True) as mock:
        route = mock.post(S2_PAPER_BATCH_URL).mock(side_effect=_batch_handler)

        res1 = fetch_papers_batch(
            input_ids,
            ws=ws,
            save=True,
            pacer=pacer,
        )
        assert res1.ok and res1.exit_code == ExitCode.OK
        assert route.call_count == 2
        assert chunk_sizes_seen == [500, 2]
        assert res1.requested_count == 502
        assert res1.resolved_count == 501
        assert res1.not_found_ids == ["DOI:10.1000/s2.paper.502"]
        assert res1.chunks_sent == 2
        assert res1.cache_hits == 0
        assert res1.saved_count == 501
        assert fc.sleeps == [1.0]  # 1 req/s between chunk 1 and chunk 2

        first_rec = res1.records[0]
        assert first_rec.identifiers.s2_paper_id == f"{1:040x}"
        assert first_rec.identifiers.doi == "10.1000/s2.paper.1"
        assert first_rec.identifiers.pmcid == "PMC1100001"
        assert first_rec.evidence_tier == EvidenceTier.L2_ABSTRACT_ONLY
        assert res1.records[1].evidence_tier == EvidenceTier.L3_METADATA_CITED

        # Rotate S2_API_KEY -> repeat batch -> MUST hit per-paper keyless cache (0 HTTP calls!)
        monkeypatch.setenv("S2_API_KEY", secret_v2)
        res2 = fetch_papers_batch(input_ids, ws=ws, save=False, pacer=pacer)
        assert res2.ok
        assert res2.chunks_sent == 0
        assert res2.cache_hits == 502
        assert route.call_count == 2  # Strictly 0 new HTTP requests!

        # Reordered subset MUST also hit per-paper cache with 0 extra HTTP requests!
        res3 = fetch_papers_batch(list(reversed(input_ids[:5])), ws=ws, save=False, pacer=pacer)
        assert res3.ok
        assert res3.chunks_sent == 0
        assert res3.cache_hits == 5
        assert route.call_count == 2

    # Audit EVERY cache file under .research/cache/ and logs/provenance.jsonl: ZERO secret leak!
    cache_files = list(ws.cache_dir.glob("*.json"))
    assert len(cache_files) == 1
    for cf in cache_files:
        txt = cf.read_text(encoding="utf-8")
        assert secret_v1 not in txt
        assert secret_v2 not in txt
        assert "x-api-key" not in txt.lower()

    prov_txt = ws.provenance_path.read_text(encoding="utf-8")
    assert secret_v1 not in prov_txt
    assert secret_v2 not in prov_txt

    # Simulate upstream 401 error echoing x-api-key & secret -> ZERO leak in stderr or envelope!
    with respx.mock(assert_all_mocked=True) as mock:
        mock.post(S2_PAPER_BATCH_URL).mock(
            return_value=httpx.Response(
                401,
                text=f"Forbidden: invalid x-api-key: {secret_v2} (api_key={secret_v2})",
            )
        )
        res_err = fetch_papers_batch(
            ["10.1000/trigger.error"],
            ws=ws,
            use_cache=False,
            pacer=pacer,
            max_retries=1,
        )
        captured = capsys.readouterr()
        assert not res_err.ok
        assert res_err.exit_code == ExitCode.TRANSIENT_ERROR
        assert secret_v2 not in captured.err
        assert "[REDACTED]" in captured.err
        assert secret_v2 not in res_err.errors[0].message


def test_semantic_scholar_cli_and_search_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ws = _make_workspace(tmp_path, "s2-cli-ws")
    secret = "s2-cli-secret-token-555444333"
    monkeypatch.setenv("S2_API_KEY", secret)
    fc = _FakeClock()
    monkeypatch.setattr(semantic_scholar.time, "sleep", fc.sleep)

    paper1 = _make_s2_paper(11, with_abstract=True)
    paper2 = _make_s2_paper(12, with_abstract=False)

    with respx.mock(assert_all_mocked=True) as mock:
        batch_route = mock.post(S2_PAPER_BATCH_URL).mock(
            return_value=httpx.Response(200, json=[paper1, paper2])
        )
        search_route = mock.get(S2_PAPER_SEARCH_URL).mock(
            return_value=httpx.Response(200, json={"total": 1, "data": [paper1]})
        )

        # CLI s2-batch via --ids
        code_ids, env_ids, err_ids = _run_cli_json(
            capsys,
            [
                "tr-discover",
                "s2-batch",
                "--ids",
                "10.1000/s2.paper.11",
                "10.1000/s2.paper.12",
                "--save",
                "--workspace",
                str(ws.root),
                "--json",
            ],
        )
        assert code_ids == int(ExitCode.OK)
        assert env_ids["ok"] is True
        assert env_ids["data"]["resolved_count"] == 2
        assert env_ids["data"]["saved_count"] == 2
        assert batch_route.call_count == 1
        assert secret not in json.dumps(env_ids)
        assert secret not in err_ids

        # CLI s2-batch via --input file hits the keyless cache (0 extra HTTP calls)
        ids_file = tmp_path / "ids.json"
        write_json(ids_file, {"ids": ["10.1000/s2.paper.11", "10.1000/s2.paper.12"]})
        code_file, env_file, _ = _run_cli_json(
            capsys,
            [
                "tr-discover",
                "s2-batch",
                "--input",
                str(ids_file),
                "--workspace",
                str(ws.root),
                "--json",
            ],
        )
        assert code_file == int(ExitCode.OK)
        assert env_file["data"]["cache_hits"] == 2
        assert batch_route.call_count == 1

        # Polite single search fallback
        pacer = S2Pacer(min_interval_sec=1.0, clock=fc.clock, sleep_fn=fc.sleep)
        s_res = search_papers("machine intelligence", limit=5, ws=ws, pacer=pacer)
        assert s_res.ok and len(s_res.records) == 1
        assert search_route.call_count == 1
        assert search_route.calls[0].request.headers.get("x-api-key") == secret
        assert secret not in str(search_route.calls[0].request.url)

        # Repeat search hits disk cache
        s_res2 = search_papers("machine intelligence", limit=5, ws=ws, pacer=pacer)
        assert s_res2.ok and s_res2.from_cache
        assert search_route.call_count == 1

    # Confirm zero secret leakage across all cached files
    for cf in ws.cache_dir.glob("*.json"):
        assert secret not in cf.read_text(encoding="utf-8")

    # Root command with missing subcommand -> USAGE_ERROR
    code_root, env_root, _ = _run_cli_json(capsys, ["tr-discover", "--json"])
    assert code_root == int(ExitCode.USAGE_ERROR)
    assert env_root["errors"][0]["code"] == "MISSING_SUBCOMMAND"
