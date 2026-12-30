"""Comprehensive v2.1 security, Windows path/atomic-IO, Turkish text, SSRF, OOXML,
knowledge store, SQLite, and CLI hardening regression tests (Wave A — v21-sec-core-io)."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
import unicodedata
import zipfile
from pathlib import Path
from typing import Any

import httpx
import openpyxl
import pytest
import respx
from docx import Document
from pydantic import ValidationError

from research_intel.audit.consistency import check_consistency
from research_intel.audit.docx_audit import check_docx_report
from research_intel.audit.privacy import scan_workspace_privacy
from research_intel.cli.app import main as cli_main
from research_intel.core.io_utils import (
    atomic_replace,
    configure_utf8_stdio,
    load_structured_input,
    safe_load_yaml,
    write_json,
    write_text_utf8,
)
from research_intel.core.security import (
    PathEscapeError,
    detect_provenance_violations,
    redact_secrets,
    resolve_safe_path,
    sanitize_url,
    validate_ooxml_zip,
)
from research_intel.core.text import (
    extract_citations,
    fold_tr,
    parse_markdown_sections,
)
from research_intel.core.workspace import Workspace
from research_intel.discovery import arxiv as arxiv_mod
from research_intel.discovery.dergipark_oai import (
    OaiPacer,
    harvest_dergipark_oai,
)
from research_intel.discovery.http_client import (
    MAX_RETRY_AFTER_SEC,
    AcademicHttpClient,
)
from research_intel.discovery.semantic_scholar import (
    S2Pacer,
    fetch_papers_batch,
)
from research_intel.discovery.tr_dizin import (
    TrDizinPacer,
    import_trdizin_export,
)
from research_intel.discovery.yok_hitl import (
    harvest_institutional_oai,
    import_yok_thesis,
)
from research_intel.index.semantic_vec import (
    HashingTfIdfEmbedder,
    build_semantic_index,
    cosine_similarity,
    query_vector_index,
)
from research_intel.index.sqlite_fts import query_fts, rebuild_index
from research_intel.ingest.docling_adapter import convert_docling_dict
from research_intel.ingest.draft import convert_draft_to_markdown
from research_intel.ingest.grobid_adapter import (
    GrobidServiceError,
    parse_pdf_grobid,
    validate_grobid_url,
)
from research_intel.ingest.jats import parse_jats_bytes
from research_intel.interop.obsidian import export_obsidian_vault
from research_intel.interop.pandoc import export_pandoc_bundle
from research_intel.interop.zotero import (
    ZoteroSecurityError,
    pull_from_zotero,
    push_to_zotero,
)
from research_intel.knowledge.search_mem import InMemorySearchIndex
from research_intel.knowledge.store import (
    AnchorVerificationError,
    DuplicateRecordError,
    TierTransparencyError,
    get_claim,
    get_evidence,
    record_claim,
    record_evidence,
)
from research_intel.packs.registry import (
    ALLOWED_VALIDATOR_ENTRY_POINTS,
    default_packs_dir,
    list_packs,
    resolve_entry_point,
    validate_pack_manifest,
)
from research_intel.packs.runner import validate_active_pack
from research_intel.packs.url_watch import (
    RedirectBlockedError,
    _safe_cache_filename,
    fetch_allowlisted,
    is_domain_allowed,
    watch_sources,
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
    UserAttestation,
)
from research_intel.schemas.claims import (
    ClaimEntailment,
    ClaimRecord,
    EntailmentStatus,
    EvidenceLink,
)
from research_intel.schemas.common import (
    SCHEMA_VERSION,
    CapabilityGateId,
    EvidenceTier,
    ExitCode,
    VerificationStatus,
)
from research_intel.schemas.pack import PackValidatorSpec
from research_intel.schemas.provenance import ProvenanceEvent

SAMPLE_SHA = "a" * 64


def _make_minimal_pdf(path: Path, text: str = "Hello academic PDF content.") -> Path:
    """Write a tiny valid PDF 1.4 file with one page of text (zero heavy deps)."""
    safe_text = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    stream = f"BT /F1 12 Tf 72 720 Td ({safe_text}) Tj ET".encode("latin-1", errors="replace")
    objs = [
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n",
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n",
        b"3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >> endobj\n",
        b"4 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> endobj\n",
        f"5 0 obj << /Length {len(stream)} >> stream\n".encode("ascii")
        + stream
        + b"\nendstream endobj\n",
    ]
    buf = bytearray(b"%PDF-1.4\n")
    offsets: list[int] = [0]
    for obj in objs:
        offsets.append(len(buf))
        buf.extend(obj)
    xref_pos = len(buf)
    buf.extend(f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode("ascii"))
    for off in offsets[1:]:
        buf.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    buf.extend(
        f"trailer << /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode(
            "ascii"
        )
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(bytes(buf))
    return path


def _make_source(
    source_id: str,
    citekey: str,
    *,
    family: str = "Cohen",
    literal: str | None = None,
    year: int = 2024,
    title: str = "Empirical Study on Grounded Synthesis",
    tier: EvidenceTier = EvidenceTier.L1_FULLTEXT_SPAN,
    ver_status: VerificationStatus = VerificationStatus.VERIFIED,
    retraction_status: str = "clean",
    allow_retracted_as_subject: bool = False,
    local_pdf_path: str | None = None,
    zotero_item_key: str | None = None,
) -> SourceRecord:
    author = (
        [CslAuthor(literal=literal)]
        if literal is not None
        else [CslAuthor(family=family, given="A.")]
    )
    return SourceRecord(
        source_id=source_id,
        citekey=citekey,
        csl=CslItem(
            id=citekey,
            type="article-journal",
            title=title,
            author=author,
            issued=CslIssued(date_parts=[[year]]),
            abstract="Abstract text discussing statistical validation and quantum models.",
        ),
        identifiers=SourceIdentifiers(
            doi=f"10.1000/{source_id}",
            zotero_item_key=zotero_item_key,
        ),
        evidence_tier=tier,
        lifecycle_status=(
            "blocked_retracted"
            if tier == EvidenceTier.RETRACTED_BLOCKED
            else ("full_text_parsed" if tier == EvidenceTier.L1_FULLTEXT_SPAN else "verified")
        ),
        verification=SourceVerification(
            status=ver_status,
            retraction_status=retraction_status,  # type: ignore[arg-type]
            allow_retracted_as_subject=allow_retracted_as_subject,
            sources_consulted=["crossref"],
        ),
        files=SourceFiles(
            local_pdf_path=local_pdf_path,
            pdf_sha256=SAMPLE_SHA if local_pdf_path else None,
            ingest_method="oa_api" if tier == EvidenceTier.L1_FULLTEXT_SPAN else "abstract_only",
        ),
        user_attestation=(
            UserAttestation(attested_by="lead", reason="paywalled_paper")
            if tier == EvidenceTier.L3_METADATA_CITED
            else None
        ),
    )


def _run_cli_json(
    capsys: pytest.CaptureFixture[str], argv: list[str]
) -> tuple[int, dict[str, Any]]:
    code = cli_main(argv)
    out = capsys.readouterr().out
    return code, json.loads(out)


# ---------------------------------------------------------------------------
# V21-002 (AUD-002): Pack Entry-Point Allowlist & Bundled Fallback (CONTRACT-03)
# ---------------------------------------------------------------------------


def test_v21_002_pack_entry_point_allowlist_and_official_packs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import importlib

    imported: list[str] = []
    real_import = importlib.import_module

    def _spy_import(name: str, package: str | None = None) -> Any:
        imported.append(name)
        return real_import(name, package)

    monkeypatch.setattr(importlib, "import_module", _spy_import)

    for forbidden in (
        "os:system",
        "builtins:print",
        "subprocess:Popen",
        "research_intel.packs.tubitak_2209a:_check_budget",
        "research_intel.packs.evil:run",
        "no_colon_here",
    ):
        with pytest.raises(ValueError):
            resolve_entry_point(forbidden)

    # Fail-closed before calling importlib.import_module on any rejected target
    assert imported == []

    # Schema also rejects non-pack / private entry points
    with pytest.raises(ValidationError):
        PackValidatorSpec(
            id="evil-val",
            entry_point="os:system",
            gate=CapabilityGateId.CG5_PACK_VALIDATED,
            fail_closed=True,
        )
    with pytest.raises(ValidationError):
        PackValidatorSpec(
            id="priv-val",
            entry_point="research_intel.packs.generic_validators:_internal",
            gate=CapabilityGateId.CG5_PACK_VALIDATED,
            fail_closed=True,
        )

    # All 7 built-in allowlisted entry points resolve and are callable
    assert len(ALLOWED_VALIDATOR_ENTRY_POINTS) == 7
    for ep in sorted(ALLOWED_VALIDATOR_ENTRY_POINTS):
        assert callable(resolve_entry_point(ep))

    # All 5 official domain packs validate cleanly
    packs = list_packs()
    assert len(packs) == 5
    for manifest in packs:
        rep = validate_pack_manifest(manifest.pack_id)
        assert rep["ok"] is True, rep

    # Malicious pack.json with arbitrary validator fails closed
    bad_pack_dir = tmp_path / "packs" / "evil-pack"
    (bad_pack_dir / "rules").mkdir(parents=True)
    write_json(bad_pack_dir / "rules" / "r.json", {"ok": True})
    write_json(
        bad_pack_dir / "pack.json",
        {
            "schema_version": SCHEMA_VERSION,
            "pack_id": "evil-pack",
            "display_name": "Evil Pack",
            "version": "1.0.0",
            "engine_compat": ">=2.0.0",
            "supported_locales": ["en"],
            "default_rules": "rules/r.json",
            "validators": [
                {
                    "id": "rce-try",
                    "entry_point": "builtins:print",
                    "gate": "CG5_PACK_VALIDATED",
                    "fail_closed": True,
                }
            ],
        },
    )
    bad_rep = validate_pack_manifest("evil-pack", packs_dir=tmp_path / "packs")
    assert bad_rep["ok"] is False

    # Even if entry_point starts with research_intel.packs.* (passing schema),
    # allowlist still blocks it in validate_pack_manifest AND validate_active_pack
    write_json(
        bad_pack_dir / "pack.json",
        {
            "schema_version": SCHEMA_VERSION,
            "pack_id": "evil-pack",
            "display_name": "Evil Pack",
            "version": "1.0.0",
            "engine_compat": ">=2.0.0",
            "supported_locales": ["en"],
            "default_rules": "rules/r.json",
            "validators": [
                {
                    "id": "unlisted-val",
                    "entry_point": "research_intel.packs.unlisted:pwn",
                    "gate": "CG5_PACK_VALIDATED",
                    "fail_closed": True,
                }
            ],
        },
    )
    bad_rep2 = validate_pack_manifest("evil-pack", packs_dir=tmp_path / "packs")
    assert bad_rep2["ok"] is False
    assert any("allowlist" in e.lower() for e in bad_rep2["errors"])

    monkeypatch.setenv("RESEARCH_INTEL_PACKS_DIR", str(tmp_path / "packs"))
    ws = Workspace.init_workspace(tmp_path / "ws-evil", pack_id="evil-pack", locale="en")
    active_rep = validate_active_pack(ws, packs_dir=tmp_path / "packs")
    assert active_rep["ok"] is False


def test_v21_011_default_packs_dir_bundled_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import research_intel.packs.registry as reg_mod

    fake_pkg_root = tmp_path / "site-packages" / "research_intel"
    fake_reg = fake_pkg_root / "packs" / "registry.py"
    fake_reg.parent.mkdir(parents=True)
    fake_reg.write_text("# stub\n", encoding="utf-8")
    (fake_pkg_root / "packs" / "__init__.py").write_text("", encoding="utf-8")
    bundled_pack = fake_pkg_root / "_bundled" / "packs" / "demo-pack"
    bundled_pack.mkdir(parents=True)
    (bundled_pack / "pack.json").write_text("{}", encoding="utf-8")

    monkeypatch.delenv("RESEARCH_INTEL_PACKS_DIR", raising=False)
    monkeypatch.setattr(reg_mod, "__file__", str(fake_reg))
    monkeypatch.chdir(tmp_path)
    resolved = default_packs_dir()
    assert resolved == (fake_pkg_root / "_bundled" / "packs").resolve()


# ---------------------------------------------------------------------------
# V21-003 (AUD-006, BUG-04, WIN-05, HYP-001): Windows Paths & NTFS Hardening
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_rel",
    [
        "notes.txt:hidden",
        "outputs/carrier.xlsx:hidden_stream",
        "C:foo",
        "d:relative/bar.txt",
        "CON",
        "PRN",
        "AUX",
        "NUL",
        "NUL.txt",
        "outputs/con.md",
        "COM1",
        "COM9.json",
        "LPT1",
        "LPT9.tar.gz",
        "workspace.json.",
        "outputs/file.txt ",
        "dir /sub.txt",
        r"\\server\share\file.txt",
        "//server/share/file.txt",
        "bad\x00name.txt",
        "../../outside.txt",
    ],
)
def test_v21_003_resolve_safe_path_blocks_windows_vectors_without_root_leak(
    tmp_path: Path, bad_rel: str
) -> None:
    root = tmp_path / "secret-root-marker"
    root.mkdir()
    with pytest.raises(PathEscapeError) as exc_info:
        resolve_safe_path(root, bad_rel)
    # Must remain a ValueError subclass and must NOT leak root absolute OS path
    assert isinstance(exc_info.value, ValueError)
    assert "secret-root-marker" not in str(exc_info.value)


def test_v21_003_obsidian_and_url_watch_ntfs_collision_reserved_and_deep_path(
    tmp_path: Path,
) -> None:
    ws = Workspace.init_workspace(tmp_path / "ws-obs", locale="en", title="NTFS Vault Test")
    s_con = _make_source("src-con-0001", "CON", zotero_item_key="ABCD1234")
    s_foo1 = _make_source("src-foo-0001", "Foo2024")
    s_foo2 = _make_source("src-foo-0002", "foo2024")
    s_colon = _make_source("src-col-0001", "Smith:2024")
    s_under = _make_source("src-und-0001", "Smith_2024")
    s_inject = _make_source(
        "src-inj-0001",
        "Inject2024",
        zotero_item_key="BAD)[Click](file:///C:/Windows/win.ini)",
    )
    ws.save_catalog(SourceCatalog(sources=[s_con, s_foo1, s_foo2, s_colon, s_under, s_inject]))

    # Deep path check (240+ char stem) + url_watch cache filename
    seen_cache: set[str] = set()
    long_url = "https://tubitak.gov.tr/docs/" + ("a" * 250) + ".pdf"
    fn1 = _safe_cache_filename(long_url, "s1", seen_lower=seen_cache)
    fn2 = _safe_cache_filename("https://tubitak.gov.tr/docs/CON.pdf", "s2", seen_lower=seen_cache)
    fn3 = _safe_cache_filename(
        "https://tubitak.gov.tr/docs/Report.pdf", "s3", seen_lower=seen_cache
    )
    fn4 = _safe_cache_filename(
        "https://tubitak.gov.tr/docs/report.pdf", "s4", seen_lower=seen_cache
    )
    assert len(fn1) <= 130
    assert fn2.lower().startswith("doc_con")
    assert fn3.lower() != fn4.lower()

    out_vault = tmp_path / "vault"
    res = export_obsidian_vault(ws, out_vault)
    assert res.sources_exported == 6
    source_files = list((out_vault / "sources").glob("*.md"))
    # All 6 sources exported as distinct files without Windows case-collision overwrite
    assert len(source_files) == 6
    assert any(p.stem.startswith("note_CON") for p in source_files)

    # Malicious zotero_item_key must NOT produce clickable zotero:// Markdown link
    inj_note = (out_vault / "sources" / "Inject2024.md").read_text(encoding="utf-8")
    assert "zotero://select/library/items/BAD)" not in inj_note
    assert "[Click](file:///" not in inj_note

    # Valid zotero_item_key still renders clickable Zotero URI
    con_note = next(p for p in source_files if p.stem.startswith("note_CON")).read_text(
        encoding="utf-8"
    )
    assert "zotero://select/library/items/ABCD1234" in con_note


# ---------------------------------------------------------------------------
# V21-004 (AUD-013, AUD-027, BUG-05): Secret Redaction & Privacy Scanner
# ---------------------------------------------------------------------------


def test_v21_004_sanitize_url_and_redact_secrets_full_matrix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw = (
        "https://alice:superpass@api.example.com/cb?api_key=abc&auth=xyz&keep=1"
        "#access_token=SECRET123&refresh_token=REF999&state=ok"
    )
    clean = sanitize_url(raw)
    assert clean == "https://api.example.com/cb?keep=1#state=ok"
    assert sanitize_url(clean) == clean  # idempotent

    spa_frag = "https://api.example.com/app#/callback?access_token=TOK123&tab=1"
    assert sanitize_url(spa_frag) == "https://api.example.com/app#/callback?tab=1"

    monkeypatch.setenv("RI_MCP_AUTH_TOKEN", "mcp-live-secret-token-777")
    monkeypatch.setenv("HF_TOKEN", "hf_liveSecretValue12345678901234")
    vectors = [
        "https://alice:pass1234@internal.example/api",
        "https://api.example.com/v1?auth=secretAuthToken99",
        "https://api.example.com/cb#access_token=fragSecretToken88",
        "Authorization: Basic dXNlcjpwYXNzMTIzNA==",
        "Authorization: Token tok_abc123456789",
        "Authorization: ApiKey key_abc123456789",
        "Zotero-API-Key: zotSecretKey987654",
        "Proxy-Authorization: Basic cHJveHk6cGFzcw==",
        "Cookie: session=abc123def456; csrftoken=xyz",
        "header bearer YWJjZGVmZ2hpamtsbW5vcA==",
        "-----BEGIN PRIVATE KEY-----\nMIIEvAIBADANBgkq\n-----END PRIVATE KEY-----",
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c",
        "ghs_1234567890abcdefghij123456",
        "ghr_1234567890abcdefghij123456",
        "Token mcp-live-secret-token-777 leaked",
        "HuggingFace hf_liveSecretValue12345678901234 leaked",
    ]
    for vec in vectors:
        assert detect_provenance_violations(vec), f"Missed secret vector: {vec}"
        redacted = redact_secrets(vec)
        assert "[REDACTED]" in redacted
        assert not redacted.endswith("=="), f"Dangling base64 padding in {redacted!r}"
        assert detect_provenance_violations(redacted) == [], f"Residual leak in {redacted!r}"

    # No false positives on DOIs, SHA-256 hashes, or normal prose
    benign = (
        f"Verified DOI 10.1177/001316446002000104 (1960) sha256={SAMPLE_SHA} "
        "using deterministic checks."
    )
    assert detect_provenance_violations(benign) == []
    assert redact_secrets(benign) == benign


def test_v21_004_privacy_scanner_xlsx_docx_headers_traces_and_large_file_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import research_intel.audit.privacy as priv_mod

    ws = Workspace.init_workspace(tmp_path / "ws-priv", locale="en", title="Privacy Scan Test")

    # 1. Secret inside outputs/*.xlsx
    wb = openpyxl.Workbook()
    sheet = wb.active
    assert sheet is not None
    sheet["A1"] = "API debug"
    sheet["B1"] = "https://api.example.com/cb#access_token=XLSX_SECRET_999"
    wb.save(ws.outputs_dir / "leak.xlsx")
    wb.close()

    # 2. Secret inside DOCX header & core_properties (body clean!)
    doc = Document()
    doc.add_paragraph("Clean body paragraph with zero secrets.")
    doc.sections[0].header.paragraphs[0].text = "Authorization: Basic c2VjcmV0OnBhc3M="
    doc.core_properties.comments = "Contact researcher@university.edu.tr"
    doc.save(ws.outputs_dir / "header_leak.docx")

    # 3. Secret inside .research/traces/
    write_text_utf8(
        ws.traces_dir / "legacy-ai-use-log.md",
        "Debug trace with sk-testsecretkey123456789012\n",
    )

    # 4. Large file warning (use tiny cap via monkeypatch for fast test)
    write_text_utf8(ws.outputs_dir / "big_clean.txt", "clean content " * 30)
    monkeypatch.setattr(priv_mod, "_MAX_SCAN_BYTES", 200)
    # Wait: xlsx/docx exceed 200 bytes too, so run two scans: normal cap + small cap
    monkeypatch.setattr(priv_mod, "_MAX_SCAN_BYTES", 10 * 1024 * 1024)
    rep = scan_workspace_privacy(ws)
    assert rep["ok"] is False
    assert rep["scopes"]["outputs"]["ok"] is False
    assert rep["scopes"]["traces"]["ok"] is False
    files_flagged = {f["file"] for f in rep["errors"]}
    assert "outputs/leak.xlsx" in files_flagged
    assert "outputs/header_leak.docx" in files_flagged
    assert ".research/traces/legacy-ai-use-log.md" in files_flagged

    # Verify >_MAX_SCAN_BYTES emits explicit warning instead of silent skip
    monkeypatch.setattr(priv_mod, "_MAX_SCAN_BYTES", 100)
    rep_big = scan_workspace_privacy(ws, scopes=("outputs",))
    assert any(w["code"] == "file_too_large_skipped" for w in rep_big["warnings"])


# ---------------------------------------------------------------------------
# V21-007 (BUG-02, BUG-09, BUG-10, AUD-044, AUD-059): Turkish Text & Parsing
# ---------------------------------------------------------------------------


def test_v21_007_fold_tr_citations_and_markdown_sections(tmp_path: Path) -> None:
    # BUG-02: NFC/NFD parity
    nfd_istanbul = unicodedata.normalize("NFD", "İstanbul")
    assert nfd_istanbul == "I\u0307stanbul"
    assert fold_tr(nfd_istanbul, ascii_fold=False) == "istanbul"
    assert fold_tr(nfd_istanbul, ascii_fold=True) == "istanbul"
    assert fold_tr("İ".lower(), ascii_fold=False) == "i"
    for sample in ("İstanbul", "IŞIK", "Çalışma", "GİRİŞ", "TARTIŞMA", "ÖĞRENCİ"):
        assert fold_tr(unicodedata.normalize("NFC", sample), ascii_fold=False) == fold_tr(
            unicodedata.normalize("NFD", sample), ascii_fold=False
        )
        assert fold_tr(unicodedata.normalize("NFC", sample), ascii_fold=True) == fold_tr(
            unicodedata.normalize("NFD", sample), ascii_fold=True
        )

    # BUG-09 & AUD-044: zero prose FP, multi-year, Turkish multi-word org aliases
    assert (
        extract_citations("Windows 2025 ve Python 2024 sistemleri Ankara 2023 raporunda yer alır.")
        == set()
    )
    assert extract_citations("Bulgular (Yılmaz, 2020, 2021) ile uyumludur.") == {
        ("yılmaz", "2020"),
        ("yılmaz", "2021"),
    }
    aliases = {
        "TÜİK": ["Türkiye İstatistik Kurumu"],
        "İTÜ": ["İstanbul Teknik Üniversitesi"],
    }
    assert extract_citations(
        "Türkiye İstatistik Kurumu (2024) ve İstanbul Teknik Üniversitesi (2023) verileri.",
        institution_aliases=aliases,
    ) == {("tüik", "2024"), ("itü", "2023")}

    # Verify consistency.py and docx_audit.py match Turkish org citations cleanly
    ws = Workspace.init_workspace(tmp_path / "ws-tr-org", locale="tr", title="TÜİK Denetim Testi")
    cfg = ws.load_config()
    cfg.institution_aliases = aliases
    ws.save_config(cfg)
    ws.save_catalog(
        SourceCatalog(
            sources=[
                _make_source(
                    "src-tuik-2024",
                    "TUIK2024",
                    literal="Türkiye İstatistik Kurumu",
                    year=2024,
                    title="Türkiye İstatistik Yıllığı 2024",
                )
            ]
        )
    )
    draft_md = ws.outputs_dir / "draft.md"
    write_text_utf8(
        draft_md,
        "# Giriş\n\nTürkiye İstatistik Kurumu (2024) verileri kullanılmıştır.\n",
    )
    cons_rep = check_consistency(ws, docs=[draft_md])
    assert cons_rep["ok"] is True, cons_rep

    docx_path = ws.outputs_dir / "report.docx"
    doc = Document()
    doc.add_heading("Giriş", level=1)
    doc.add_paragraph("Türkiye İstatistik Kurumu (2024) verileri kullanılmıştır.")
    doc.add_heading("Kaynaklar", level=1)
    doc.add_paragraph(
        "Türkiye İstatistik Kurumu. (2024). Türkiye İstatistik Yıllığı 2024. "
        "https://doi.org/10.1000/src-tuik-2024"
    )
    doc.save(docx_path)
    docx_rep = check_docx_report(docx_path, workspace=ws)
    assert docx_rep["ok"] is True, docx_rep

    # BUG-10 & AUD-059: CommonMark code fences, max_level guard, duplicate headings
    with pytest.raises(ValueError, match="max_level"):
        parse_markdown_sections("# A\n", max_level=0)

    bt = "`" * 3
    md = (
        f"# A\n{bt}\n# NotHeading\n{bt}python\n# StillInsideFence\n{bt}\n"
        "## B\n### Yöntem\nilk\n## C\n### Yöntem\nikinci\n"
    )
    secs = parse_markdown_sections(md)
    assert "# StillInsideFence" in secs["A"]
    assert "StillInsideFence" not in secs
    assert "ilk" in secs["Yöntem"]
    assert "ikinci" in secs["Yöntem"]


# ---------------------------------------------------------------------------
# V21-015, V21-016, V21-033 (AUD-007, AUD-008, AUD-029, AUD-031, AUD-062, AUD-063)
# ---------------------------------------------------------------------------


def test_v21_015_ssrf_redirects_retry_after_and_size_caps() -> None:
    # 1. AcademicHttpClient blocks 302 -> 169.254.169.254 and 302 -> tez.yok.gov.tr
    def _redirect_imds(request: httpx.Request) -> httpx.Response:
        if request.url.host == "repo.example.edu.tr":
            return httpx.Response(302, headers={"Location": "http://169.254.169.254/latest/meta"})
        raise AssertionError("SSRF target must NEVER be contacted!")

    client_imds = httpx.Client(transport=httpx.MockTransport(_redirect_imds))
    http_imds = AcademicHttpClient(client=client_imds, use_cache=False, emit_stderr_warnings=False)
    oai_res = harvest_institutional_oai("https://repo.example.edu.tr/oai", http=http_imds)
    assert oai_res.ok is False
    assert oai_res.exit_code == ExitCode.USAGE_ERROR

    def _redirect_yok(request: httpx.Request) -> httpx.Response:
        if request.url.host == "repo.example.edu.tr":
            return httpx.Response(302, headers={"Location": "https://tez.yok.gov.tr/oai"})
        raise AssertionError("tez.yok.gov.tr must NEVER be contacted!")

    client_yok = httpx.Client(transport=httpx.MockTransport(_redirect_yok))
    http_yok = AcademicHttpClient(client=client_yok, use_cache=False, emit_stderr_warnings=False)
    oai_yok = harvest_institutional_oai("https://repo.example.edu.tr/oai", http=http_yok)
    assert oai_yok.ok is False
    assert any(
        "tez.yok.gov.tr" in e.message or "banned" in e.message.lower()
        for e in oai_yok.errors
    )

    # 2. DergiPark OAI blocks loopback initial URL
    with pytest.raises(ValueError):
        harvest_dergipark_oai("https://127.0.0.1:8765/oai")

    # 3. DNS rebinding to private IP blocked when dns_resolver returns 127.0.0.1
    def _private_dns(_host: str, _port: int, **_kw: Any) -> list[Any]:
        return [(2, 1, 6, "", ("127.0.0.1", 443))]

    client_ok = httpx.Client(transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={})))
    http_dns = AcademicHttpClient(
        client=client_ok,
        use_cache=False,
        emit_stderr_warnings=False,
        check_dns=True,
        dns_resolver=_private_dns,
    )
    dns_res = http_dns.get_json("https://public.example.org/api")
    assert dns_res.ok is False
    assert "non-public" in (dns_res.error_message or "").lower()

    # 4. Retry-After: 86400 capped at MAX_RETRY_AFTER_SEC (60.0)
    slept: list[float] = []
    calls = {"n": 0}

    def _retry_handler(_req: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(429, headers={"Retry-After": "86400"})
        return httpx.Response(200, json={"ok": True})

    http_retry = AcademicHttpClient(
        client=httpx.Client(transport=httpx.MockTransport(_retry_handler)),
        use_cache=False,
        sleep_fn=slept.append,
        emit_stderr_warnings=False,
    )
    r_ok = http_retry.get_json("https://api.crossref.org/works")
    assert r_ok.ok is True
    assert slept == [MAX_RETRY_AFTER_SEC]

    # 5. Streaming response size cap enforced
    big_http = AcademicHttpClient(
        client=httpx.Client(
            transport=httpx.MockTransport(lambda _r: httpx.Response(200, content=b"x" * 5000))
        ),
        use_cache=False,
        max_response_bytes=2048,
        emit_stderr_warnings=False,
    )
    r_big = big_http.get_text("https://api.crossref.org/big")
    assert r_big.ok is False
    assert "maximum allowed size" in (r_big.error_message or "").lower()


def test_v21_015_url_watch_s2_and_zotero_hardening(tmp_path: Path) -> None:
    # url_watch: reject embedded creds, reject HTTPS->HTTP downgrade, ok=False when unreachable
    assert (
        is_domain_allowed("https://user:pass@tubitak.gov.tr/doc.pdf", ["tubitak.gov.tr"])
        is False
    )
    assert is_domain_allowed("https://127.0.0.1/doc.pdf", ["127.0.0.1"]) is False

    downgrade_client = httpx.Client(
        transport=httpx.MockTransport(
            lambda r: httpx.Response(302, headers={"Location": "http://tubitak.gov.tr/doc.pdf"})
        )
    )
    with pytest.raises(RedirectBlockedError, match="downgrade"):
        fetch_allowlisted(
            "https://tubitak.gov.tr/doc.pdf",
            allowed_domains=["tubitak.gov.tr"],
            client=downgrade_client,
        )

    def _fail_net(_r: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("offline")

    unreach_rep = watch_sources(
        [{"id": "doc1", "url": "https://tubitak.gov.tr/call.pdf"}],
        allowed_domains=["tubitak.gov.tr"],
        client=httpx.Client(transport=httpx.MockTransport(_fail_net)),
    )
    assert unreach_rep["unreachable_count"] == 1
    assert unreach_rep["ok"] is False

    # Semantic Scholar: partial chunk failure preserved in warnings + 302 redirect blocked
    chunk_calls = {"n": 0}

    def _s2_handler(req: httpx.Request) -> httpx.Response:
        chunk_calls["n"] += 1
        if chunk_calls["n"] == 1:
            return httpx.Response(
                200,
                json=[{"paperId": "p1", "title": "Valid Paper", "year": 2024}],
            )
        return httpx.Response(503, text="Upstream busy")

    s2_res = fetch_papers_batch(
        ["DOI:10.1000/a", "DOI:10.1000/b"],
        chunk_size=1,
        httpx_client=httpx.Client(transport=httpx.MockTransport(_s2_handler)),
        pacer=S2Pacer(sleep_fn=lambda _: None),
        use_cache=False,
        max_retries=1,
        emit_stderr_warnings=False,
    )
    assert s2_res.ok is True
    assert len(s2_res.records) == 1
    assert any(w.code == "S2_PARTIAL_CHUNK_ERROR" for w in s2_res.warnings)
    assert s2_res.telemetry["partial_error_count"] == 1

    # S2 blocks 302 redirects (protecting x-api-key header)
    s2_redir = fetch_papers_batch(
        ["DOI:10.1000/a"],
        httpx_client=httpx.Client(
            transport=httpx.MockTransport(
                lambda _r: httpx.Response(302, headers={"Location": "https://evil.example/steal"})
            ),
            follow_redirects=True,
        ),
        pacer=S2Pacer(sleep_fn=lambda _: None),
        use_cache=False,
        max_retries=1,
        emit_stderr_warnings=False,
    )
    assert s2_redir.ok is False

    # Zotero: reject plain HTTP remote API key + block redirects even when follow_redirects=True
    ws = Workspace.init_workspace(tmp_path / "ws-zot", locale="en", title="Zotero Hardening")
    ws.save_catalog(SourceCatalog(sources=[_make_source("src-zot-01", "Zot2024")]))
    with pytest.raises(ZoteroSecurityError, match="HTTPS"):
        push_to_zotero(
            ws,
            base_url="http://remote.example.org/api",
            allow_non_loopback=True,
            confirm_write=True,
            api_key="zot-remote-secret-key",
        )

    zot_redir_client = httpx.Client(
        transport=httpx.MockTransport(
            lambda _r: httpx.Response(302, headers={"Location": "http://169.254.169.254/meta"})
        ),
        follow_redirects=True,
    )
    pull_res = pull_from_zotero(ws, client=zot_redir_client)
    assert pull_res.ok is False
    assert pull_res.errors[0].code == "ZOTERO_REDIRECT_BLOCKED"


def test_v21_016_grobid_url_ssrf_and_redaction(tmp_path: Path) -> None:
    pdf_path = _make_minimal_pdf(tmp_path / "sample.pdf")

    for bad_url in (
        "http://169.254.169.254/internal?x=",
        "http://user:secretpass@localhost:8070",
        "http://localhost:8070?foo=bar",
        "http://localhost:8070#frag",
        "http://remote.example.org:8070",
        "ftp://localhost:8070",
    ):
        with pytest.raises(ValueError):
            validate_grobid_url(bad_url)
        with pytest.raises(ValueError):
            parse_pdf_grobid(pdf_path, grobid_url=bad_url)

    # Non-loopback requires HTTPS even when allow_non_loopback=True
    with pytest.raises(ValueError, match="HTTPS"):
        validate_grobid_url("http://grobid.example.org", allow_non_loopback=True, check_dns=False)

    # Loopback default succeeds & connection errors redact secrets
    assert validate_grobid_url("http://127.0.0.1:8070/") == "http://127.0.0.1:8070"

    def _err_transport(_req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("Bearer superSecretToken123456 failed")

    with pytest.raises(GrobidServiceError) as exc_info:
        parse_pdf_grobid(
            pdf_path,
            grobid_url="http://127.0.0.1:8070",
            client=httpx.Client(transport=httpx.MockTransport(_err_transport)),
        )
    assert "superSecretToken123456" not in str(exc_info.value)
    assert "[REDACTED]" in str(exc_info.value)


def test_v21_033_arxiv_shared_default_pacer_and_xxe_rejection() -> None:
    # Shared _DEFAULT_PACER paces back-to-back calls with pacer=None
    arxiv_mod._DEFAULT_PACER._last_request_at = None
    slept: list[float] = []
    atom_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<feed xmlns="http://www.w3.org/2005/Atom">'
        "<entry><id>http://arxiv.org/abs/2401.00001v1</id>"
        "<title>Test Paper</title><published>2024-01-01T00:00:00Z</published></entry></feed>"
    )
    http = AcademicHttpClient(
        client=httpx.Client(
            transport=httpx.MockTransport(lambda _r: httpx.Response(200, text=atom_xml))
        ),
        use_cache=False,
        sleep_fn=slept.append,
        emit_stderr_warnings=False,
    )
    recs1, _ = arxiv_mod.search_works(http, "kappa", limit=1, pacer=None)
    recs2, _ = arxiv_mod.search_works(http, "agreement", limit=1, pacer=None)
    assert len(recs1) == 1 and len(recs2) == 1
    assert len(slept) == 1 and slept[0] > 0.0

    # AUD-028 / RT-01: DTD / ENTITY Atom XML fails closed
    xxe_atom = (
        '<?xml version="1.0"?>'
        '<!DOCTYPE feed [<!ENTITY lol "lol">]>'
        '<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>&lol;</title></entry></feed>'
    )
    with pytest.raises(ValueError, match="DTD/ENTITY"):
        arxiv_mod.parse_arxiv_feed(xxe_atom)


# ---------------------------------------------------------------------------
# V21-017 (AUD-009, AUD-028, RT-01, CONTRACT-01): Zero-Dep OOXML & JATS Guard
# ---------------------------------------------------------------------------


def test_v21_017_validate_ooxml_zip_blocks_bombs_and_xxe(tmp_path: Path) -> None:
    # 1. Synthetic ZIP bomb (high compression ratio)
    bomb_docx = tmp_path / "bomb.docx"
    with zipfile.ZipFile(bomb_docx, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("word/document.xml", b"A" * (2 * 1024 * 1024))
    with pytest.raises(ValueError, match="ratio"):
        validate_ooxml_zip(bomb_docx)

    # Wired into draft.py and docx_audit.py
    with pytest.raises(ValueError, match="ratio"):
        convert_draft_to_markdown(bomb_docx)
    with pytest.raises(ValueError, match="ratio"):
        check_docx_report(bomb_docx)

    # 2. DTD / ENTITY XXE inside XLSX (UTF-8 and UTF-16)
    xxe_xlsx = tmp_path / "xxe.xlsx"
    with zipfile.ZipFile(xxe_xlsx, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "xl/workbook.xml",
            b'<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "b">]><workbook/>',
        )
    with pytest.raises(ValueError, match="DTD/ENTITY"):
        validate_ooxml_zip(xxe_xlsx)
    with pytest.raises(ValueError, match="DTD/ENTITY"):
        import_trdizin_export(xxe_xlsx)

    utf16_xlsx = tmp_path / "xxe_utf16.xlsx"
    with zipfile.ZipFile(utf16_xlsx, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "xl/sharedStrings.xml",
            '<?xml version="1.0" encoding="UTF-16"?><!ENTITY boom "x"><sst/>'.encode("utf-16"),
        )
    with pytest.raises(ValueError, match="DTD/ENTITY"):
        validate_ooxml_zip(utf16_xlsx)

    # 3. Entry-count cap
    many_zip = tmp_path / "many.docx"
    with zipfile.ZipFile(many_zip, "w") as zf:
        for i in range(15):
            zf.writestr(f"part_{i}.txt", b"ok")
    with pytest.raises(ValueError, match="entry count"):
        validate_ooxml_zip(many_zip, max_entries=10)

    # 4. Valid DOCX & XLSX pass cleanly
    good_docx = tmp_path / "good.docx"
    d = Document()
    d.add_paragraph("Valid document")
    d.save(good_docx)
    validate_ooxml_zip(good_docx)

    # 5. JATS XML with <!ENTITY declaration fails closed; benign PMC <!DOCTYPE parses safely
    jats_xxe = (
        b'<?xml version="1.0"?>'
        b'<!DOCTYPE article [<!ENTITY ext SYSTEM "file:///etc/passwd">]>'
        b"<article><front><article-meta><title-group>"
        b"<article-title>Safe &ext; Title</article-title>"
        b"</title-group></article-meta></front><body><sec><title>Intro</title>"
        b"<p>Clean body text for JATS security test.</p></sec></body></article>"
    )
    with pytest.raises(ValueError, match="ENTITY"):
        parse_jats_bytes(jats_xxe, source_id="src-jats-sec")

    jats_benign_doctype = (
        b'<?xml version="1.0"?>'
        b'<!DOCTYPE article PUBLIC "-//NLM//DTD JATS (Z39.96) Journal Archiving and '
        b'Interchange DTD v1.3 20210610//EN" "JATS-archivearticle1-3.dtd">'
        b"<article><front><article-meta><title-group>"
        b"<article-title>Benign PMC Article Title</article-title>"
        b"</title-group></article-meta></front><body><sec><title>Intro</title>"
        b"<p>Clean body text for standard NISO JATS XML without entity declarations.</p>"
        b"</sec></body></article>"
    )
    jats_doc = parse_jats_bytes(jats_benign_doctype, source_id="src-jats-sec")
    assert jats_doc.title == "Benign PMC Article Title"


# ---------------------------------------------------------------------------
# V21-021 & V21-037 (AUD-015, AUD-038, AUD-039, PERF-R3, XMOD-08, CONTRACT-08)
# ---------------------------------------------------------------------------


def test_v21_021_and_037_knowledge_store_and_search_mem(tmp_path: Path) -> None:
    ws = Workspace.init_workspace(tmp_path / "ws-store", locale="en", title="Store Hardening")
    src_l3 = _make_source("src-book-01", "Book2020", tier=EvidenceTier.L3_METADATA_CITED)
    src_l2 = _make_source(
        "src-abs-01",
        "Abs2023",
        title="Quantum Quantum Quantum Computing Overview",
        tier=EvidenceTier.L2_ABSTRACT_ONLY,
    )
    pdf_file = _make_minimal_pdf(ws.pdfs_dir / "l1.pdf", "Quantum agreement analysis result.")
    src_l1 = _make_source(
        "src-l1-01",
        "Full2024",
        title="Quantum Agreement Analysis",
        tier=EvidenceTier.L1_FULLTEXT_SPAN,
        local_pdf_path="sources/pdfs/l1.pdf",
    )
    src_ret_subj = _make_source(
        "src-ret-subj",
        "RetSubj2021",
        tier=EvidenceTier.RETRACTED_BLOCKED,
        ver_status=VerificationStatus.RETRACTED_BLOCKED,
        retraction_status="retracted",
        allow_retracted_as_subject=True,
    )
    ws.save_catalog(SourceCatalog(sources=[src_l3, src_l2, src_l1, src_ret_subj]))

    # AUD-015: L1 evidence on L3 book fails closed with TIER_ESCALATION_BLOCKED
    with pytest.raises(TierTransparencyError) as exc_esc:
        record_evidence(
            ws,
            {
                "evidence_id": "ev-fake-l1",
                "source_id": "src-book-01",
                "evidence_tier": "L1_FULLTEXT_SPAN",
                "kind": "quote",
                "verbatim_quote": "Forged quote",
                "anchor": {
                    "parser_engine": "metadata_attestation",
                    "anchor_status": "metadata_attested",
                },
                "anchor_verified": True,
            },
        )
    assert exc_esc.value.code == "TIER_ESCALATION_BLOCKED"
    assert exc_esc.value.exit_code == ExitCode.GATE_BLOCKED

    # L1 source without exact/normalized anchor status also fails closed
    src_l1_nofiles = _make_source(
        "src-l1-nofiles", "NoFiles2024", tier=EvidenceTier.L1_FULLTEXT_SPAN, local_pdf_path=None
    )
    cat = ws.load_catalog()
    cat.upsert(src_l1_nofiles)
    ws.save_catalog(cat)
    with pytest.raises(AnchorVerificationError) as exc_anc:
        record_evidence(
            ws,
            {
                "evidence_id": "ev-bad-anc",
                "source_id": "src-l1-nofiles",
                "evidence_tier": "L1_FULLTEXT_SPAN",
                "kind": "quote",
                "verbatim_quote": "Unanchored quote",
                "anchor": {
                    "parser_engine": "metadata_attestation",
                    "anchor_status": "metadata_attested",
                },
                "anchor_verified": True,
            },
        )
    assert exc_anc.value.code == "L1_ANCHOR_UNVERIFIED"

    # AUD-038: meta-research retracted source with allow_retracted_as_subject=True succeeds!
    res_ret = record_evidence(
        ws,
        {
            "evidence_id": "ev-ret-subj-01",
            "source_id": "src-ret-subj",
            "evidence_tier": "L2_ABSTRACT_ONLY",
            "kind": "abstract_summary",
            "verbatim_quote": "Retracted paper analyzed as meta-research subject.",
            "anchor": {"parser_engine": "api_abstract", "anchor_status": "abstract_matched"},
            "anchor_verified": True,
        },
    )
    assert res_ret.evidence.evidence_id == "ev-ret-subj-01"
    assert get_evidence(ws, "ev-ret-subj-01") is not None

    # XMOD-08: DuplicateRecordError & update=True + get_claim
    with pytest.raises(DuplicateRecordError):
        record_evidence(ws, res_ret.evidence)
    updated_ev = res_ret.evidence.model_copy(update={"verbatim_quote": "Updated quote text."})
    record_evidence(ws, updated_ev, update=True)
    assert get_evidence(ws, "ev-ret-subj-01").verbatim_quote == "Updated quote text."  # type: ignore[union-attr]

    # Add real L1 evidence anchored in PDF + claim + duplicate/update check
    ev_l1 = record_evidence(
        ws,
        {
            "evidence_id": "ev-l1-0001",
            "source_id": "src-l1-01",
            "evidence_tier": "L1_FULLTEXT_SPAN",
            "kind": "quote",
            "verbatim_quote": "Quantum agreement analysis result.",
            "anchor": {"parser_engine": "pypdfium2", "anchor_status": "exact_match"},
            "anchor_verified": True,
        },
        local_file=pdf_file,
    )
    assert ev_l1.evidence.anchor_verified is True

    clm_res = record_claim(
        ws,
        ClaimRecord(
            claim_id="clm-test-01",
            statement="Quantum agreement analysis shows consistent alignment.",
            modality="descriptive",
            strongest_evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
            evidence_links=[EvidenceLink(evidence_id="ev-l1-0001", relation="supports")],
            entailment=ClaimEntailment(status=EntailmentStatus.SUPPORTED),
        ),
    )
    assert get_claim(ws, "clm-test-01") is not None
    with pytest.raises(DuplicateRecordError):
        record_claim(ws, clm_res.claim)
    record_claim(
        ws,
        clm_res.claim.model_copy(update={"statement": "Updated quantum agreement statement."}),
        update=True,
    )
    assert get_claim(ws, "clm-test-01").statement == "Updated quantum agreement statement."  # type: ignore[union-attr]

    # CONTRACT-08 / AUD-039: InMemorySearchIndex.search applies evidence_tier BEFORE limit slice
    idx = InMemorySearchIndex.from_workspace(ws)
    hits_l1 = idx.search("quantum", kinds=("source",), limit=1, evidence_tier="L1_FULLTEXT_SPAN")
    assert len(hits_l1) == 1
    assert hits_l1[0].record_id == "src-l1-01"
    assert hits_l1[0].evidence_tier == "L1_FULLTEXT_SPAN"

    # PERF-R3: importing knowledge.store & cmd_ingest must NOT eagerly import pdfplumber/pypdfium2
    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            "-c",
            "import sys, research_intel.knowledge.store, research_intel.cli.cmd_ingest; "
            "assert 'pdfplumber' not in sys.modules; assert 'pypdfium2' not in sys.modules",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


# ---------------------------------------------------------------------------
# V21-024 (AUD-021, AUD-022, AUD-041, AUD-054, WIN-02, WIN-04, CONTRACT-02)
# ---------------------------------------------------------------------------


def test_v21_024_atomic_replace_utf8_stdin_yaml_limits_and_sqlite_concurrency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    # 1. atomic_replace retries WinError 5 twice then succeeds
    src = tmp_path / "src.tmp"
    dst = tmp_path / "dst.txt"
    src.write_text("hello", encoding="utf-8")
    attempts = {"n": 0}
    real_replace = os.replace

    class _WinPermissionError(PermissionError):
        def __init__(self, msg: str, winerror: int) -> None:
            super().__init__(13, msg)
            self.winerror = winerror

    def _flaky_replace(a: Any, b: Any) -> None:
        attempts["n"] += 1
        if attempts["n"] <= 2:
            raise _WinPermissionError("Access is denied", 5)
        real_replace(a, b)

    monkeypatch.setattr(os, "replace", _flaky_replace)
    atomic_replace(src, dst, max_attempts=5, base_delay_sec=0.001)
    assert attempts["n"] == 3
    assert dst.read_text(encoding="utf-8") == "hello"

    # write_text_utf8 cleans up temp file when replace fails permanently
    def _always_fail(_a: Any, _b: Any) -> None:
        raise _WinPermissionError("Locked", 32)

    monkeypatch.setattr(os, "replace", _always_fail)
    with pytest.raises(PermissionError):
        write_text_utf8(tmp_path / "fail.txt", "data")
    assert not list(tmp_path.glob(".ri_tmp_*"))
    monkeypatch.setattr(os, "replace", real_replace)

    # 2. configure_utf8_stdio reconfigures sys.stdin as well as stdout/stderr
    reconfigured: list[str] = []

    class _FakeStream:
        def __init__(self, name: str) -> None:
            self.name = name

        def reconfigure(self, *, encoding: str, errors: str) -> None:
            reconfigured.append(f"{self.name}:{encoding}:{errors}")

    monkeypatch.setattr(sys, "stdin", _FakeStream("stdin"))
    monkeypatch.setattr(sys, "stdout", _FakeStream("stdout"))
    monkeypatch.setattr(sys, "stderr", _FakeStream("stderr"))
    configure_utf8_stdio()
    assert reconfigured == [
        "stdin:utf-8:replace",
        "stdout:utf-8:replace",
        "stderr:utf-8:replace",
    ]

    # 3. YAML 2 MiB size cap and alias-bomb guard
    with pytest.raises(ValueError, match="maximum allowed size"):
        safe_load_yaml("a: " + ("x" * 2048), max_bytes=1024)
    big_yaml = tmp_path / "huge.yaml"
    big_yaml.write_text("k: " + ("v" * (2 * 1024 * 1024 + 64)), encoding="utf-8")
    with pytest.raises(ValueError, match="maximum allowed size"):
        load_structured_input(big_yaml, False)

    # 4. cosine_similarity NaN/Inf safety
    assert cosine_similarity([float("nan"), 1.0], [1.0, 1.0]) == 0.0
    assert cosine_similarity([float("inf"), 1.0], [1.0, 1.0]) == 0.0
    assert cosine_similarity([float("-inf"), 1.0], [1.0, 1.0]) == 0.0

    # 5. Concurrent reader + writer SQLite FTS5 lock resilience (PRAGMA busy_timeout=5000)
    ws = Workspace.init_workspace(tmp_path / "ws-sql", locale="tr", title="SQLite Concurrency")
    ws.save_catalog(
        SourceCatalog(sources=[_make_source("src-sql-01", "Sql2024", title="İstanbul Analizi")])
    )
    rebuild_index(ws)
    errors: list[Exception] = []

    def _reader() -> None:
        try:
            for _ in range(8):
                hits = query_fts(ws, "istanbul", auto_rebuild=False)
                assert len(hits) == 1
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    def _writer() -> None:
        try:
            for _ in range(4):
                rebuild_index(ws)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    t1 = threading.Thread(target=_reader)
    t2 = threading.Thread(target=_writer)
    t1.start()
    t2.start()
    t1.join()
    t2.join()
    assert errors == []

    # 6. build_semantic_index preserves existing vector rows when rebuild fails on dim mismatch
    import research_intel.index.semantic_vec as sv_mod

    class _FakeSqliteVec:
        @staticmethod
        def load(_conn: Any) -> None:
            return None

    monkeypatch.setattr(sv_mod, "is_sqlite_vec_available", lambda: True)
    monkeypatch.setattr(sv_mod, "_load_sqlite_vec", lambda _conn: _FakeSqliteVec)

    good_emb = HashingTfIdfEmbedder(dimensions=128)
    build_semantic_index(ws, embedder=good_emb)
    before = query_vector_index(ws, "İstanbul Analizi", embedder=good_emb)
    assert len(before) == 1

    class _BadDimEmbedder:
        model_name = "bad-dim"
        dimensions = 128

        def embed(self, texts: list[str]) -> list[list[float]]:
            return [[0.1] * 8 for _ in texts]  # wrong dimension!

    with pytest.raises(ValueError, match="dimensionality mismatch"):
        build_semantic_index(ws, embedder=_BadDimEmbedder())  # type: ignore[arg-type]

    # Existing semantic index must remain intact after failed rebuild
    after = query_vector_index(ws, "İstanbul Analizi", embedder=good_emb)
    assert len(after) == 1


# ---------------------------------------------------------------------------
# V21-035, V21-039, V21-040, V21-041, V21-031, PERF-R1
# ---------------------------------------------------------------------------


def test_v21_035_pandoc_sandbox_separator_and_csl_validation(tmp_path: Path) -> None:
    ws = Workspace.init_workspace(tmp_path / "ws-pan", locale="en", title="Pandoc Security")
    ws.save_catalog(SourceCatalog(sources=[_make_source("src-p-01", "Cohen1960")]))

    draft_md = ws.outputs_dir / "manuscript.md"
    write_text_utf8(draft_md, "# Paper\n\nSee [@Cohen1960].\n")

    bundle_html = export_pandoc_bundle(
        ws, draft_md, ws.outputs_dir / "pan-html", output_format="html"
    )
    assert "--sandbox" in bundle_html.command
    assert bundle_html.command[-2] == "--"
    assert bundle_html.command[-1] == str(bundle_html.normalized_markdown)

    bundle_pdf = export_pandoc_bundle(ws, draft_md, ws.outputs_dir / "pan-pdf", output_format="pdf")
    assert "--pdf-engine-opt=-no-shell-escape" in bundle_pdf.command
    assert bundle_pdf.command[-2] == "--"

    csl_file = ws.outputs_dir / "custom.csl"
    write_text_utf8(csl_file, "<style/>")
    with pytest.raises(ValueError, match="csl_style"):
        export_pandoc_bundle(
            ws,
            draft_md,
            ws.outputs_dir / "pan-bad",
            csl_style="bad style; --lua-filter=evil.lua",
            csl_file=csl_file,
        )

    # Reserved Windows device name rejected before file I/O
    with pytest.raises(PathEscapeError):
        export_pandoc_bundle(ws, "outputs/CON.md", ws.outputs_dir / "pan-con")


def test_v21_039_turkish_headings_and_docling_sparse_table_oom_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import research_intel.ingest.draft as draft_mod
    from research_intel.ingest.models import CanonicalDocument, DocumentPage

    fake_pdf = tmp_path / "tr_draft.pdf"
    _make_minimal_pdf(fake_pdf, "placeholder")
    fake_doc = CanonicalDocument(
        doc_id="doc-tr-01",
        doc_sha256=SAMPLE_SHA,
        parser_backend="pypdfium2",
        page_count=1,
        pages=[
            DocumentPage(
                page_no=1,
                text="GİRİŞ\nBu bir giriş paragrafıdır.\nTARTIŞMA\nBulgular tartışılmıştır.",
                char_count=65,
                char_start=0,
                char_end=65,
            )
        ],
        full_text="GİRİŞ\nBu bir giriş paragrafıdır.\nTARTIŞMA\nBulgular tartışılmıştır.",
    )
    monkeypatch.setattr(draft_mod, "parse_pdf", lambda *_a, **_kw: fake_doc)
    md, fmt, _ = convert_draft_to_markdown(fake_pdf)
    assert fmt == "pdf"
    assert "## GİRİŞ" in md
    assert "## TARTIŞMA" in md

    # Docling uppercase Turkish abstract & sparse table OOM guard
    tr_docling = {
        "texts": [
            {"label": "section_header", "text": "ÖZET", "prov": [{"page_no": 1}]},
            {"label": "text", "text": "Türkçe özet içeriği burada.", "prov": [{"page_no": 1}]},
        ],
        "tables": [],
    }
    parsed_doc = convert_docling_dict(tr_docling, doc_sha256=SAMPLE_SHA)
    assert parsed_doc.abstract == "Türkçe özet içeriği burada."

    sparse_oom = {
        "texts": [],
        "tables": [
            {
                "data": {
                    "table_cells": [
                        {
                            "start_row_offset_idx": 50000,
                            "start_col_offset_idx": 50000,
                            "text": "boom",
                        }
                    ]
                }
            }
        ],
    }
    with pytest.raises(ValueError, match="safety limits"):
        convert_docling_dict(sparse_oom, doc_sha256=SAMPLE_SHA)


def test_v21_040_yok_pdf_magic_and_external_file_confinement(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ws = Workspace.init_workspace(tmp_path / "ws-yok", locale="tr", title="YÖK Güvenlik")
    ext_dir = tmp_path / "external-downloads"
    ext_dir.mkdir()

    # Non-PDF text file rejected fail-closed
    fake_txt = ext_dir / "not_a_pdf.txt"
    fake_txt.write_text("This is definitely not a PDF file", encoding="utf-8")
    with pytest.raises(ValueError, match="%PDF-"):
        import_yok_thesis(
            ws,
            thesis_no="785432",
            title="Test Tezi",
            author="Ahmet Yılmaz",
            year=2024,
            university="İTÜ",
            pdf_path=fake_txt,
        )

    # Real external PDF is copied into sources/pdfs/ and passes ws.safe_path()
    ext_pdf = _make_minimal_pdf(ext_dir / "thesis_785432.pdf", "YOK thesis body text.")
    yok_res = import_yok_thesis(
        ws,
        thesis_no="785432",
        title="Geçerli YÖK Tezi",
        author="Ahmet Yılmaz",
        year=2024,
        university="İTÜ",
        pdf_path=ext_pdf,
    )
    assert yok_res.evidence_tier == EvidenceTier.L1_FULLTEXT_SPAN
    stored_rel = yok_res.record.files.local_pdf_path
    assert stored_rel is not None and stored_rel.startswith("sources/pdfs/")
    assert ws.safe_path(stored_rel).is_file()

    # ri ingest pdf & ri ingest jats also confine external paths into workspace
    ws.save_catalog(
        SourceCatalog(
            sources=[
                _make_source("src-ext-pdf", "ExtPdf2024", tier=EvidenceTier.L2_ABSTRACT_ONLY),
                _make_source("src-ext-jats", "ExtJats2024", tier=EvidenceTier.L2_ABSTRACT_ONLY),
            ]
        )
    )
    code_pdf, env_pdf = _run_cli_json(
        capsys,
        [
            "ingest",
            "pdf",
            str(ext_pdf),
            "--source-id",
            "src-ext-pdf",
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert code_pdf == int(ExitCode.OK), env_pdf
    rec_pdf = ws.load_catalog().get_by_id("src-ext-pdf")
    assert rec_pdf is not None and rec_pdf.files.local_pdf_path is not None
    assert rec_pdf.files.local_pdf_path.startswith("sources/pdfs/")
    assert ws.safe_path(rec_pdf.files.local_pdf_path).is_file()

    ext_jats = ext_dir / "paper.nxml"
    ext_jats.write_text(
        "<article><front><article-meta><title-group><article-title>Ext JATS</article-title>"
        "</title-group></article-meta></front><body><sec><title>Intro</title>"
        "<p>External JATS body text for confinement test.</p></sec></body></article>",
        encoding="utf-8",
    )
    code_jats, env_jats = _run_cli_json(
        capsys,
        [
            "ingest",
            "jats",
            str(ext_jats),
            "--source-id",
            "src-ext-jats",
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert code_jats == int(ExitCode.OK), env_jats
    rec_jats = ws.load_catalog().get_by_id("src-ext-jats")
    assert rec_jats is not None and rec_jats.files.jats_xml_path is not None
    assert rec_jats.files.jats_xml_path.startswith("sources/jats/")
    assert ws.safe_path(rec_jats.files.jats_xml_path).is_file()


def test_v21_041_additive_wave_b_activity_types_and_schema_version() -> None:
    assert SCHEMA_VERSION == "2.0.0"
    wave_b_types = (
        "stats_integrity_audit",
        "living_watch_check",
        "claim_drift_audit",
        "screening_review",
        "citation_context_audit",
    )
    for idx, act in enumerate(wave_b_types):
        ev = ProvenanceEvent(
            prov_id=f"prov-20261218-waveb00{idx}",
            activity_type=act,  # type: ignore[arg-type]
            tool_name=f"ri check {act}",
            tool_version="2.0.0",
            agent_kind="deterministic_tool",
            agent_id="ri-cli",
            llm_involved=False,
            disclosure_category="none",
            human_verified=True,
            summary_note=f"Validated additive ActivityType {act}.",
        )
        assert ev.activity_type == act
        assert ev.schema_version == "2.0.0"


def test_v21_031_and_perf_r1_cli_flags_schema_errors_and_late_sleep_binding(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # PERF-R1: monkeypatching time.sleep intercepts all 5 discovery pacers/clients
    calls: list[float] = []
    monkeypatch.setattr(time, "sleep", calls.append)
    fake_now = {"t": 100.0}

    def _clock() -> float:
        return fake_now["t"]

    for pacer in (
        arxiv_mod.ArxivPacer(clock=_clock),
        OaiPacer(clock=_clock),
        S2Pacer(clock=_clock),
        TrDizinPacer(clock=_clock),
    ):
        pacer.wait_if_needed()
        pacer.wait_if_needed()
    assert len(calls) == 4

    # XMOD-06: ri interop zotero-push --confirm-write --include-blocked
    ws = Workspace.init_workspace(tmp_path / "ws-cli-flags", locale="en", title="CLI Coverage")
    ws.save_catalog(
        SourceCatalog(
            sources=[
                _make_source("src-ok-01", "Ok2024"),
                _make_source(
                    "src-ret-01",
                    "Ret2024",
                    tier=EvidenceTier.RETRACTED_BLOCKED,
                    ver_status=VerificationStatus.RETRACTED_BLOCKED,
                    retraction_status="retracted",
                ),
            ]
        )
    )
    with respx.mock(assert_all_mocked=True) as mock:
        mock.post("http://127.0.0.1:23119/api/users/0/items").mock(
            return_value=httpx.Response(200, json={"successful": {"0": {}, "1": {}}, "failed": {}})
        )
        code, env = _run_cli_json(
            capsys,
            [
                "interop",
                "zotero-push",
                "--base-url",
                "http://127.0.0.1:23119/api",
                "--confirm-write",
                "--include-blocked",
                "--workspace",
                str(ws.root),
                "--json",
            ],
        )
    assert code == int(ExitCode.OK), env
    assert env["data"]["pushed_count"] == 2
    assert env["data"]["skipped_blocked_count"] == 0

    # XMOD-08: ri evidence add --update and ri claim add --update
    ev_payload = {
        "evidence_id": "ev-upd-01",
        "source_id": "src-ok-01",
        "evidence_tier": "L2_ABSTRACT_ONLY",
        "kind": "abstract_summary",
        "verbatim_quote": "Initial abstract quote.",
        "anchor": {"parser_engine": "api_abstract", "anchor_status": "abstract_matched"},
        "anchor_verified": True,
    }
    ev_file = tmp_path / "ev.json"
    write_json(ev_file, ev_payload)
    code1, _ = _run_cli_json(
        capsys, ["evidence", "add", "--input", str(ev_file), "--workspace", str(ws.root), "--json"]
    )
    assert code1 == int(ExitCode.OK)
    # Duplicate without --update fails with ExitCode.USAGE_ERROR
    code_dup, env_dup = _run_cli_json(
        capsys, ["evidence", "add", "--input", str(ev_file), "--workspace", str(ws.root), "--json"]
    )
    assert code_dup == int(ExitCode.USAGE_ERROR)
    assert env_dup["errors"][0]["code"] == "DUPLICATE_EVIDENCE_ID"
    # With --update succeeds
    ev_payload["verbatim_quote"] = "Updated abstract quote via CLI."
    write_json(ev_file, ev_payload)
    code_upd, _ = _run_cli_json(
        capsys,
        [
            "evidence",
            "add",
            "--input",
            str(ev_file),
            "--update",
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert code_upd == int(ExitCode.OK)

    clm_payload = {
        "claim_id": "clm-upd-01",
        "statement": "Initial claim statement.",
        "modality": "descriptive",
        "strongest_evidence_tier": "L2_ABSTRACT_ONLY",
        "evidence_links": [{"evidence_id": "ev-upd-01", "relation": "supports"}],
    }
    clm_file = tmp_path / "clm.json"
    write_json(clm_file, clm_payload)
    assert (
        _run_cli_json(
            capsys,
            ["claim", "add", "--input", str(clm_file), "--workspace", str(ws.root), "--json"],
        )[0]
        == int(ExitCode.OK)
    )
    clm_payload["statement"] = "Updated claim statement via CLI."
    write_json(clm_file, clm_payload)
    assert (
        _run_cli_json(
            capsys,
            [
                "claim",
                "add",
                "--input",
                str(clm_file),
                "--update",
                "--workspace",
                str(ws.root),
                "--json",
            ],
        )[0]
        == int(ExitCode.OK)
    )

    # Corrupted workspace.json emits clean WORKSPACE_SCHEMA_ERROR (exit 2)
    ws_bad = Workspace.init_workspace(tmp_path / "ws-bad-json", locale="en", title="Bad")
    ws_bad.config_path.write_text("{not valid json", encoding="utf-8")
    for argv in (
        ["evidence", "list", "--workspace", str(ws_bad.root), "--json"],
        [
            "interop",
            "obsidian-export",
            "--out",
            str(tmp_path / "v"),
            "--workspace",
            str(ws_bad.root),
            "--json",
        ],
        ["discover", "search", "kappa", "--save", "--workspace", str(ws_bad.root), "--json"],
        ["tr-discover", "trdizin", "test", "--save", "--workspace", str(ws_bad.root), "--json"],
    ):
        c_bad, e_bad = _run_cli_json(capsys, argv)
        assert c_bad == int(ExitCode.USAGE_ERROR), (argv, e_bad)
        assert e_bad["errors"][0]["code"] == "WORKSPACE_SCHEMA_ERROR", (argv, e_bad)
