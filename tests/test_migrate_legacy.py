"""Comprehensive lossless legacy migration tests (v0.1 tubitak-2209a-kit -> v2.0)."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest
from openpyxl import Workbook

from research_intel.cli.app import main as cli_main
from research_intel.core.io_utils import (
    read_json,
    read_jsonl,
    sha256_file,
    write_json,
    write_text_utf8,
)
from research_intel.core.security import detect_provenance_violations
from research_intel.core.workspace import Workspace
from research_intel.migrate.legacy import migrate_legacy, rollback_migration
from research_intel.schemas import (
    CliEnvelope,
    EvidenceTier,
    EvidenceUnit,
    ExitCode,
    ProvenanceEvent,
    SourceCatalog,
    WorkflowState,
    WorkspaceConfig,
)

MATRIX_COLUMNS = [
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


def _run_cli_json(
    capsys: pytest.CaptureFixture[str], argv: list[str]
) -> tuple[int, dict[str, Any]]:
    code = cli_main(argv)
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    CliEnvelope.model_validate(payload)
    return code, payload


def _snapshot_tree_hashes(root: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d != ".git")
        for fname in sorted(filenames):
            full = Path(dirpath) / fname
            out[full.relative_to(root).as_posix()] = sha256_file(full)
    return out


def _build_realistic_legacy_workspace(root: Path) -> Path:
    """Create a realistic synthetic v0.1 tubitak-2209a-kit student workspace."""
    root.mkdir(parents=True, exist_ok=True)

    # 1. project.json
    write_json(
        root / "project.json",
        {
            "project": {
                "title": "Türkçe Akademik Metinlerde Kanıt Tutarlılığı Değerlendirmesi",
                "short_name": "kanit-tutarlilik",
                "keywords": ["kanıt", "doğrulama", "tutarlılık", "açık bilim"],
                "scientific_field": "Bilgisayar Bilimleri",
                "priority_area": "Yapay Zekâ ve Veri Bilimi",
                "project_type": "software",
            },
            "team": {
                "lead": {
                    "name": "Ayşe Yılmaz",
                    "department": "Bilgisayar Mühendisliği",
                    "year": "4",
                },
                "members": [{"name": "Mehmet Kaya", "department": "İstatistik"}],
                "advisor": {
                    "name": "Prof. Dr. Zeynep Demir",
                    "title": "Prof. Dr.",
                    "institution": "Örnek Üniversitesi",
                },
            },
            "call": {"rules_file": "2209a-2026.json"},
            "timeline": {"duration_months": 10, "start": "2026-12-01"},
            "budget": {
                "total_tl": 7500,
                "items": {
                    "Makine Teçhizat": 0,
                    "Hizmet Alımı": 4000,
                    "Sarf Malzemesi": 2500,
                    "Ulaşım": 1000,
                },
            },
            "documents": {
                "proposal": "report/drafts/proposal.md",
                "tybs": "report/tybs/tybs-application.md",
                "external_source_registry": None,
            },
            "checks": {
                "extra_brands": ["AcmeCloud"],
                "internal_id_patterns": ["INTERNAL-\\d+"],
                "institution_aliases": {"TÜİK": "Türkiye İstatistik Kurumu"},
                "ethics_required": False,
            },
            "ai_tools": ["Claude Code", "Codex"],
        },
    )

    # 2. sources/references.json + verification sidecar + PDF + leaked cache (BUG-02)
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
                "abstract": "Introduces kappa as a chance-corrected coefficient of agreement.",
                "status": "VERIFIED",
                "notes": "Temel yöntem kaynağı",
            },
            {
                "id": "tuik2024",
                "type": "web",
                "authors": ["Türkiye İstatistik Kurumu"],
                "cite_as": "TÜİK",
                "year": 2024,
                "title": "Yükseköğretim Araştırma İstatistikleri",
                "venue": "TÜİK Resmi Yayını",
                "url": "https://data.tuik.gov.tr/example",
                "status": "PUBLISHER_PAGE",
                "notes": "Resmi istatistik verisi",
            },
            {
                "id": "unverified2025",
                "type": "preprint",
                "authors": ["Örnek, A."],
                "year": 2025,
                "title": "Henüz Doğrulanmamış Ön Baskı",
                "venue": "arXiv (ön baskı)",
                "url": "https://arxiv.org/abs/2501.00001",
                "status": "NOT_FOUND",
            },
        ],
    )
    write_json(
        root / "sources" / "verification" / "cohen1960.json",
        {
            "id": "cohen1960",
            "status": "VERIFIED",
            "agreeing_sources": ["crossref", "openalex"],
            "checked_utc": "2026-10-15T10:30:00Z",
        },
    )
    (root / "sources" / "pdf").mkdir(parents=True, exist_ok=True)
    (root / "sources" / "pdf" / "cohen1960.pdf").write_bytes(b"%PDF-1.4\n%fake-pdf-bytes\n")

    # Legacy cache that might contain leaked API keys (BUG-02 -> skipped on migration!)
    write_json(
        root / "sources" / "cache" / "openalex_old.json",
        {"url": "https://api.openalex.org/works?api_key=LEAKED_OLD_KEY_12345"},
    )

    # 3. sources/literature-matrix.xlsx (all 14 Turkish columns)
    wb = Workbook()
    ws_sheet = wb.active
    ws_sheet.title = "Matris"
    ws_sheet.append(MATRIX_COLUMNS)
    ws_sheet.append(
        [
            "cohen1960",
            "Cohen, J.",
            1960,
            "A Coefficient of Agreement for Nominal Scales",
            "Nominal ölçeklerde değerlendiriciler arası uyumu ölçmek",
            "Şans düzeltmeli istatistiksel katsayı türetimi",
            "Kuramsal örnek tablolar",
            "Kappa katsayısı şans uyumunu düzelterek tutarlı ölçüm sağlar.",
            "Marjinal dağılım çarpıklığına duyarlıdır.",
            "Önerilen değerlendirme protokolünün ana metriğidir.",
            "10.1177/001316446002000104",
            "VERIFIED",
            "PDF tam metin",
            "Ayşe / 2026-10-16",
        ]
    )
    ws_sheet.append(
        [
            "tuik2024",
            "Türkiye İstatistik Kurumu",
            2024,
            "Yükseköğretim Araştırma İstatistikleri",
            "Ulusal öğrenci araştırma göstergelerini derlemek",
            "Resmi kayıt istatistikleri",
            "Türkiye geneli üniversiteler",
            "TAM METİN OKUNMADI — yalnız özet istatistik tablosu incelendi.",
            "Bölüm bazlı kırılım sınırlıdır.",
            "Giriş bölümündeki bağlam verisi.",
            None,
            "PUBLISHER_PAGE",
            "Özet tablo",
            "Mehmet / 2026-10-17",
        ]
    )
    wb.save(root / "sources" / "literature-matrix.xlsx")

    # 4. sources/search-log.md
    write_text_utf8(
        root / "sources" / "search-log.md",
        "# Literatür arama günlüğü\n\n"
        "| Tarih | Veri tabanı | Query | Filtre | Sonuç | Taranan | Dahil | Not |\n"
        "| --- | --- | --- | --- | --- | --- | --- | --- |\n"
        "| 2026-10-15 | Crossref | nominal agreement kappa | 1960-2026 | "
        "42 | 15 | 1 | Temel kaynak |\n",
    )

    # 5. logs/ai-use-log.md WITH raw secret, email, TCKN, and prompt dump to test privacy scrubbing
    write_text_utf8(
        root / "logs" / "ai-use-log.md",
        "# ÜYZ kullanım kaydı\n\n"
        "| Tarih | Araç / sürüm | Aşama / bölüm | Nitelik | Çıktı dosyası | İnsan doğrulaması |\n"
        "| --- | --- | --- | --- | --- | --- |\n"
        "| 2026-10-18 | Claude Sonnet 4.6 | Yöntem dil düzenleme | "
        "Akademik üslup kontrolü | report/drafts/proposal.md | Ayşe 2026-10-18 |\n"
        "| 2026-10-19 | Codex GPT-5.4 | "
        "Analiz kodu https://api.openalex.org/works?api_key=TOPSECRET999 | "
        "Authorization: Bearer tok_supersecret123456 email student@uni.edu.tr "
        "TCKN 10000000146 System prompt: secret | "
        "analysis/run_stats.py | Mehmet 2026-10-19 |\n",
    )
    write_text_utf8(
        root / "logs" / "decisions.md",
        "# Kararlar\n\n- Wilson güven aralığı seçildi.\n",
    )
    write_text_utf8(root / "logs" / "open-questions.md", "# Açık Sorular\n\n- [ ] Etik muafiyet.\n")

    # 6. Drafts, analysis, figures, data, mock-data, legacy copied motor skills
    write_text_utf8(
        root / "report" / "drafts" / "proposal.md",
        "# Özet\nGerçek öğrenci öneri taslağı metni burada yer almaktadır.\n"
        "# 1. Giriş\nProblem tanımı ve önemi ayrıntılı yazılmıştır.\n"
        "# 4. Yöntem\nCohen (1960) katsayısı ile değerlendirme yapılacaktır.\n",
    )
    write_text_utf8(
        root / "report" / "tybs" / "tybs-application.md",
        "## Başlık\nTürkçe Akademik Metinlerde Kanıt Tutarlılığı Değerlendirmesi\n"
        "## Özet\nTYBS özet taslağı metni.\n"
        "## 1.1 Konunun Önemi\nDetaylı giriş metni.\n",
    )
    write_json(root / "report" / "mock-data.json", {"values": [{"field": "n", "value": "99999"}]})
    write_text_utf8(root / "analysis" / "run_stats.py", "print('ok')\n")
    (root / "figures").mkdir(parents=True, exist_ok=True)
    (root / "figures" / "fig1.png").write_bytes(b"\x89PNG\r\n\x1a\nFAKEPNG")
    write_text_utf8(root / "data" / "clean.csv", "id,score\n1,0.92\n")
    write_text_utf8(
        root / ".claude" / "skills" / "old-v01-skill" / "SKILL.md",
        "---\nname: old-v01-skill\n---\nLegacy copied skill that must not migrate.\n",
    )

    return root


# ---------------------------------------------------------------------------
# 1. --dry-run Makes Zero Writes
# ---------------------------------------------------------------------------


def test_migrate_legacy_dry_run_makes_zero_writes(tmp_path: Path) -> None:
    legacy_dir = _build_realistic_legacy_workspace(tmp_path / "legacy-v01")
    out_dir = tmp_path / "migrated-out"
    before = _snapshot_tree_hashes(legacy_dir)

    report = migrate_legacy(legacy_dir, out_dir=out_dir, dry_run=True)
    assert report["ok"] is True
    assert report["dry_run"] is True
    assert report["counts"]["sources"] == 3
    assert report["counts"]["evidence_units"] == 2
    assert report["counts"]["l1_fulltext_sources"] == 0
    assert report["counts"]["l2_abstract_sources"] == 1
    assert report["counts"]["l3_metadata_sources"] == 1
    assert report["counts"]["blocked_sources"] == 1
    assert report["counts"]["ai_log_scrubbed_rows"] == 1

    # ZERO writes: target dir not created, source dir untouched byte-for-byte
    assert not out_dir.exists()
    assert _snapshot_tree_hashes(legacy_dir) == before


# ---------------------------------------------------------------------------
# 2. --out Lossless Conversion & Full Pydantic v2 Validation + Idempotency
# ---------------------------------------------------------------------------


def test_migrate_legacy_out_lossless_and_schema_valid(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    legacy_dir = _build_realistic_legacy_workspace(tmp_path / "legacy-v01")
    out_dir = tmp_path / "v2-workspace"
    before_legacy = _snapshot_tree_hashes(legacy_dir)

    report = migrate_legacy(legacy_dir, out_dir=out_dir)
    assert report["ok"] is True, report["errors"]
    assert report["pack_id"] == "tubitak-2209a"
    assert report["pack_stage"] == "tybs-check"
    assert report["skipped_legacy_cache"] is True
    assert report["backup_manifest"] is not None
    assert Path(report["backup_manifest"]).is_file()

    # Source legacy directory was NEVER modified
    assert _snapshot_tree_hashes(legacy_dir) == before_legacy

    # Validate workspace.json -> WorkspaceConfig
    ws = Workspace.open(out_dir)
    cfg = WorkspaceConfig.model_validate(read_json(ws.config_path))
    assert cfg.locale == "tr"
    assert cfg.active_pack.pack_id == "tubitak-2209a"
    assert cfg.active_pack.rules_file == "rules/2209a-2026.json"
    assert cfg.project_type == "software_system"
    assert len(cfg.researchers) == 3
    assert cfg.institution_aliases == {"Türkiye İstatistik Kurumu": ["TÜİK"]}
    assert cfg.pack_config["budget"]["total_tl"] == 7500
    assert cfg.pack_config["documents"]["tybs"] == "outputs/tybs/tybs-application.md"

    # Validate state/workflow.json -> WorkflowState
    state = WorkflowState.model_validate(read_json(ws.state_path))
    assert state.pack_stage is not None
    assert state.pack_stage.pack_id == "tubitak-2209a"
    assert state.pack_stage.current_stage == "tybs-check"
    assert state.counters.l1_fulltext_sources == 0  # NEVER fabricate L1!
    assert state.counters.l2_abstract_sources == 1
    assert state.counters.l3_metadata_sources == 1
    assert state.counters.blocked_sources == 1

    # Validate sources/catalog.json -> SourceCatalog (honest tiers, zero fabricated L1)
    catalog = SourceCatalog.model_validate(read_json(ws.catalog_path))
    assert len(catalog.sources) == 3
    by_ck = {s.citekey: s for s in catalog.sources}
    assert by_ck["cohen1960"].evidence_tier == EvidenceTier.L2_ABSTRACT_ONLY
    assert by_ck["cohen1960"].retraction_status == "unchecked"
    assert by_ck["cohen1960"].identifiers.doi == "10.1177/001316446002000104"
    assert by_ck["cohen1960"].local_pdf_path == "sources/pdfs/cohen1960.pdf"
    assert by_ck["tuik2024"].evidence_tier == EvidenceTier.L3_METADATA_CITED
    assert by_ck["tuik2024"].user_attestation is not None
    assert by_ck["unverified2025"].evidence_tier == EvidenceTier.UNVERIFIED_BLOCKED
    assert by_ck["unverified2025"].verification.vor_status == "preprint_only"
    assert all(s.evidence_tier != EvidenceTier.L1_FULLTEXT_SPAN for s in catalog.sources)

    # Validate knowledge/evidence.jsonl -> EvidenceUnit (legacy_import=True, span_verified=False)
    ev_rows = read_jsonl(ws.evidence_path)
    assert len(ev_rows) == 2
    ev_units = [EvidenceUnit.model_validate(row) for row in ev_rows]
    for unit in ev_units:
        assert unit.structured_values["legacy_import"] is True
        assert unit.structured_values["span_verified"] is False
        assert unit.anchor_verified is False
        assert unit.anchor.parser_engine == "legacy_import"
        assert unit.anchor.anchor_status == "legacy_unanchored"
        assert unit.evidence_tier != EvidenceTier.L1_FULLTEXT_SPAN

    # Validate logs/provenance.jsonl -> ProvenanceEvent (ZERO raw secrets/emails/TCKN/prompts!)
    prov_rows = read_jsonl(ws.provenance_path)
    assert len(prov_rows) == 3  # 2 legacy AI log rows + 1 legacy_migration event
    prov_text = ws.provenance_path.read_text(encoding="utf-8")
    for forbidden in (
        "TOPSECRET999",
        "tok_supersecret123456",
        "student@uni.edu.tr",
        "10000000146",
        "System prompt:",
    ):
        assert forbidden not in prov_text
    for row in prov_rows:
        ev = ProvenanceEvent.model_validate(row)
        assert ev.privacy_scrubbed is True
        assert detect_provenance_violations(ev) == []

    # Verify lossless artifact preservation + BUG-02 cache exclusion + zero copied motor skills
    assert (out_dir / "outputs" / "drafts" / "proposal.md").is_file()
    assert (out_dir / "outputs" / "tybs" / "tybs-application.md").is_file()
    assert (out_dir / "outputs" / "mock-data.json").is_file()
    assert (out_dir / "sources" / "pdfs" / "cohen1960.pdf").read_bytes() == (
        legacy_dir / "sources" / "pdf" / "cohen1960.pdf"
    ).read_bytes()
    assert (out_dir / "analysis" / "run_stats.py").is_file()
    assert (out_dir / "figures" / "fig1.png").read_bytes() == (
        legacy_dir / "figures" / "fig1.png"
    ).read_bytes()
    assert (out_dir / "data" / "clean.csv").is_file()
    assert (out_dir / "logs" / "decisions.md").is_file()
    assert (out_dir / "knowledge" / "synthesis" / "legacy-search-log.md").is_file()
    assert (out_dir / "sources" / "search_log.jsonl").is_file()
    from research_intel.audit.screening import load_search_log

    search_log_entries = load_search_log(ws)
    assert len(search_log_entries) == 1
    assert search_log_entries[0].schema_version == "2.0.0"
    assert search_log_entries[0].raw_count == 42
    assert search_log_entries[0].dedup_count == 15
    assert search_log_entries[0].saved_count == 1
    assert search_log_entries[0].providers == ["crossref"]
    assert search_log_entries[0].query == "nominal agreement kappa"
    assert (out_dir / ".gitattributes").is_file()
    gitattributes_text = (out_dir / ".gitattributes").read_text(encoding="utf-8")
    assert "* text=auto eol=lf" in gitattributes_text
    assert "*.ps1 text eol=crlf" in gitattributes_text
    assert (out_dir / ".research" / "traces" / "legacy-ai-use-log.md").is_file()
    assert not (out_dir / "sources" / "cache").exists()
    assert not (out_dir / ".claude" / "skills").exists()
    assert (out_dir / "CLAUDE.md").read_text(encoding="utf-8") == "@AGENTS.md\n"

    # Existing --out workspace requires --force guard (V21-025)
    blocked_overwrite = migrate_legacy(legacy_dir, out_dir=out_dir)
    assert blocked_overwrite["ok"] is False
    assert any("--force" in e for e in blocked_overwrite["errors"])

    # Idempotency check with force=True produces identical deterministic IDs & no duplicate lines
    report2 = migrate_legacy(legacy_dir, out_dir=out_dir, force=True)
    assert report2["ok"] is True
    assert len(read_jsonl(ws.evidence_path)) == 2
    assert len(read_jsonl(ws.provenance_path)) == 3
    assert [r["evidence_id"] for r in read_jsonl(ws.evidence_path)] == [
        u.evidence_id for u in ev_units
    ]

    # Migrated workspace passes `ri doctor --workspace ... --json`!
    code, doc_res = _run_cli_json(capsys, ["doctor", "--workspace", str(out_dir), "--json"])
    assert code == int(ExitCode.OK), doc_res
    assert doc_res["ok"] is True


# ---------------------------------------------------------------------------
# 3. --in-place + --rollback Exact SHA-256 Byte Parity & Tamper Protection
# ---------------------------------------------------------------------------


def test_migrate_legacy_in_place_and_rollback_exact_sha256_parity(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    legacy_dir = _build_realistic_legacy_workspace(tmp_path / "in-place-legacy")
    before_hashes = _snapshot_tree_hashes(legacy_dir)

    # 1. Run --in-place via CLI
    code, mig_res = _run_cli_json(
        capsys, ["migrate-legacy", str(legacy_dir), "--in-place", "--json"]
    )
    assert code == int(ExitCode.OK), mig_res
    assert mig_res["ok"] is True
    manifest_path = mig_res["data"]["backup_manifest"]
    assert manifest_path and Path(manifest_path).is_file()

    # Verify v2.0 files exist and legacy leaked cache was removed
    assert (legacy_dir / "workspace.json").is_file()
    assert (legacy_dir / "sources" / "catalog.json").is_file()
    assert (legacy_dir / "knowledge" / "evidence.jsonl").is_file()
    assert (legacy_dir / "logs" / "provenance.jsonl").is_file()
    assert not (legacy_dir / "sources" / "cache").exists()

    # 2. Verify --rollback --dry-run does not modify anything
    code, rb_dry = _run_cli_json(
        capsys, ["migrate-legacy", "--rollback", manifest_path, "--dry-run", "--json"]
    )
    assert code == int(ExitCode.OK)
    assert rb_dry["data"]["dry_run"] is True
    assert (legacy_dir / "workspace.json").is_file()

    # 3. Run real --rollback via CLI -> restores EXACT byte-for-byte SHA-256 parity!
    code, rb_res = _run_cli_json(
        capsys, ["migrate-legacy", "--rollback", manifest_path, "--json"]
    )
    assert code == int(ExitCode.OK), rb_res
    assert rb_res["ok"] is True
    assert rb_res["data"]["restored_count"] == len(before_hashes)

    after_hashes = _snapshot_tree_hashes(legacy_dir)
    assert after_hashes == before_hashes


def test_rollback_fails_closed_on_corrupted_backup(tmp_path: Path) -> None:
    legacy_dir = _build_realistic_legacy_workspace(tmp_path / "corrupt-test")
    res = migrate_legacy(legacy_dir, in_place=True)
    assert res["ok"] is True
    manifest_path = Path(res["backup_manifest"])
    manifest = read_json(manifest_path)

    # Tamper with a backed-up file
    tampered = Path(manifest["backup_files_dir"]) / "project.json"
    tampered.write_bytes(tampered.read_bytes() + b"CORRUPTED")

    rb = rollback_migration(manifest_path)
    assert rb["ok"] is False
    assert any("corrupted" in e.lower() for e in rb["errors"])
    # Target workspace was NOT wiped because pre-verification failed closed
    assert (legacy_dir / "workspace.json").is_file()


def test_in_place_refuses_dirty_git_without_allow_dirty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    legacy_dir = _build_realistic_legacy_workspace(tmp_path / "dirty-git-legacy")
    monkeypatch.setattr("research_intel.migrate.legacy._is_git_dirty", lambda _p: True)

    blocked = migrate_legacy(legacy_dir, in_place=True)
    assert blocked["ok"] is False
    assert any("uncommitted changes" in e.lower() for e in blocked["errors"])
    assert not (legacy_dir / "workspace.json").exists()

    allowed = migrate_legacy(legacy_dir, in_place=True, allow_dirty=True)
    assert allowed["ok"] is True
    assert (legacy_dir / "workspace.json").is_file()


# ---------------------------------------------------------------------------
# 4. V21-025 Hardening: CG3 full_text_read, Pending UYZ, Scrubbed Trace,
#    Orphan .research/ Rollback, UTF-8 git status, project.example.json & --force
# ---------------------------------------------------------------------------


def test_v21_025_cg3_pending_uyz_scrubbed_trace_rollback_and_cli_flags(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import subprocess

    from research_intel.audit.capability_gates import evaluate_gates
    from research_intel.audit.privacy import scan_workspace_privacy
    from research_intel.migrate.legacy import _is_git_dirty
    from research_intel.schemas.common import CapabilityGateId

    legacy_dir = _build_realistic_legacy_workspace(tmp_path / "legacy-v21")
    # Append pending UYZ rows ('Bekliyor — ekip kontrol etmeli' & 'Ad / tarih')
    ai_log = legacy_dir / "logs" / "ai-use-log.md"
    ai_log.write_text(
        ai_log.read_text(encoding="utf-8")
        + "| 2026-10-20 | Claude | Literatür | Özet | report/drafts/proposal.md "
        "| Bekliyor — ekip kontrol etmeli |\n"
        + "| 2026-10-21 | Codex | Taslak | Taslak | report/drafts/proposal.md | Ad / tarih |\n",
        encoding="utf-8",
    )

    out_dir = tmp_path / "migrated-v21"
    report = migrate_legacy(legacy_dir, out_dir=out_dir)
    assert report["ok"] is True, report["errors"]
    assert report["next_steps"]
    assert len(report["warnings"]) == len(set(report["warnings"]))

    ws = Workspace.open(out_dir)

    # 1. AUD-026: L2/L3 evidence units carry full_text_read=False -> CG3 PASS
    ev_units = [EvidenceUnit.model_validate(r) for r in read_jsonl(ws.evidence_path)]
    for unit in ev_units:
        assert unit.structured_values.get("full_text_read") is False
    cg3_rep = evaluate_gates(ws, gates=[CapabilityGateId.CG3_EVIDENCE_LINKED])
    assert cg3_rep["ok"] is True, cg3_rep["errors"]

    # 2. AUD-027 & AUD-056: Pending UYZ rows -> human_verified=False; report/ -> outputs/
    prov_events = [ProvenanceEvent.model_validate(r) for r in read_jsonl(ws.provenance_path)]
    pending_evs = [
        e
        for e in prov_events
        if "Bekliyor" in (e.summary_note or "") or "Ad / tarih" in (e.summary_note or "")
    ]
    assert len(pending_evs) == 2
    assert all(e.human_verified is False for e in pending_evs)
    assert all("outputs/drafts/proposal.md" in e.generated_entity_ids for e in pending_evs)
    assert not any(
        gid.startswith("report/") for e in prov_events for gid in e.generated_entity_ids
    )

    # 3. AUD-027: .research/traces/legacy-ai-use-log.md scrubbed -> ri check privacy exit 0!
    trace_file = out_dir / ".research" / "traces" / "legacy-ai-use-log.md"
    trace_text = trace_file.read_text(encoding="utf-8")
    for secret in ("TOPSECRET999", "tok_supersecret123456", "student@uni.edu.tr", "10000000146"):
        assert secret not in trace_text
    priv = scan_workspace_privacy(ws)
    assert priv["ok"] is True, priv["leaks"]

    # 4. AUD-036: --in-place + --rollback leaves ZERO orphan .research/ directory!
    ip_dir = _build_realistic_legacy_workspace(tmp_path / "inplace-no-research")
    assert not (ip_dir / ".research").exists()
    ip_res = migrate_legacy(ip_dir, in_place=True)
    assert ip_res["ok"] is True
    manifest = read_json(ip_res["backup_manifest"])
    assert manifest["had_research_dir"] is False
    rb_res = rollback_migration(ip_res["backup_manifest"])
    assert rb_res["ok"] is True
    assert not (ip_dir / ".research").exists()

    # 5. AUD-056: uninitialized kit with only project.example.json gives clear guidance
    uninit_dir = tmp_path / "uninit-kit"
    uninit_dir.mkdir()
    write_json(uninit_dir / "project.example.json", {"project": {"title": "Örnek"}})
    uninit_res = migrate_legacy(uninit_dir, out_dir=tmp_path / "uninit-out")
    assert uninit_res["ok"] is False
    assert any("project.example.json" in e for e in uninit_res["errors"])

    # 6. AUD-023 / WIN-01: _is_git_dirty uses UTF-8 encoding & catches TimeoutExpired
    fake_repo = tmp_path / "git-repo"
    (fake_repo / ".git").mkdir(parents=True)
    captured_kwargs: dict[str, Any] = {}

    def _fake_git_run(cmd: list[str], **kwargs: Any) -> Any:
        captured_kwargs.update(kwargs)
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=30)

    monkeypatch.setattr("research_intel.migrate.legacy.subprocess.run", _fake_git_run)
    assert _is_git_dirty(fake_repo) is False
    assert captured_kwargs.get("encoding") == "utf-8"
    assert captured_kwargs.get("errors") == "replace"
    assert captured_kwargs.get("timeout") == 30

    # 7. CLI --force and --allow-dirty flags work end-to-end
    code_no_force, env_no_force = _run_cli_json(
        capsys, ["migrate-legacy", str(legacy_dir), "--out", str(out_dir), "--json"]
    )
    assert code_no_force == int(ExitCode.USAGE_ERROR)
    assert env_no_force["ok"] is False

    code_force, env_force = _run_cli_json(
        capsys, ["migrate-legacy", str(legacy_dir), "--out", str(out_dir), "--force", "--json"]
    )
    assert code_force == int(ExitCode.OK), env_force
    assert env_force["ok"] is True

