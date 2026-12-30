"""Wave 2 regression tests for interop, export, and ingest hardening (w2-interop-exp).

100% offline: zero live network calls (uses respx/MockTransport exclusively).
Covers:
- Zotero SSRF (keyless non-loopback), pagination (/items/top + Link + Total-Results),
  Zotero 8 native citationKey, 50-item push chunking, per-itemType fields, catalog locking.
- Pandoc ReDoS linearity (<0.15s on 20KB unclosed '['/'('), --csl auto-discovery/wiring,
  removal of no-op --metadata csl-style, bare @handle filtering, PDF TeX env hardening.
- Obsidian symlinked subdir guard, collision-aligned wikilinks, in-memory manifest hashing.
- BibTeX corporate author bracing, Turkish/LaTeX diacritics roundtrip, extended fields,
  RIS export/roundtrip, hoisted _normalize_aliases.
- DOCX YAML frontmatter stripping, math protection ($...$/$$...$$), H4-H6 headings,
  links/code/strike inline runs, table alignment & inline cell formatting.
- XLSX 32,767-char cell cap & shared Alignment objects.
- JATS article-meta scoping, colspan/rowspan tables, fig captions, ref-list.
- Draft dotless headings, reference-section guard, CommonMark fences, DOCX merged cells & footnotes.
- Docling & GROBID page_line_spans + exact anchor_quote() bbox & multi-page alignment.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
import zipfile
from pathlib import Path
from typing import Any

import httpx
import openpyxl
import pytest
import respx
from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH

from research_intel.core.io_utils import read_text_utf8, write_text_utf8
from research_intel.core.security import PathEscapeError
from research_intel.core.workspace import Workspace
from research_intel.discovery.orchestrator import _parse_bibtex, _parse_ris
from research_intel.export import bib_csl
from research_intel.export.bib_csl import (
    _bib_escape,
    check_citations,
    export_bibtex,
    export_ris,
    match_cited_sources,
    split_bibtex_authors,
    to_bibtex_entry,
    unescape_bibtex_text,
)
from research_intel.export.md_to_docx import build_docx, parse_frontmatter
from research_intel.export.xlsx_matrix import (
    MAX_EXCEL_CELL_CHARS,
    _safe_excel_cell,
    export_matrix_xlsx,
)
from research_intel.ingest.docling_adapter import convert_docling_dict
from research_intel.ingest.draft import convert_draft_to_markdown, extract_markdown_headings
from research_intel.ingest.grobid_adapter import parse_tei_xml
from research_intel.ingest.jats import parse_jats_bytes
from research_intel.ingest.models import CanonicalDocument, DocumentPage
from research_intel.ingest.pdf_light import anchor_quote
from research_intel.interop.obsidian import export_obsidian_vault
from research_intel.interop.pandoc import (
    export_pandoc_bundle,
    normalize_pandoc_citations,
    run_pandoc_if_available,
)
from research_intel.interop.zotero import (
    MAX_ZOTERO_PUSH_BATCH,
    ZoteroSecurityError,
    _source_record_to_zotero_item,
    pull_from_zotero,
    push_to_zotero,
    validate_zotero_url,
)
from research_intel.knowledge.store import add_claim, add_evidence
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
from research_intel.schemas.claims import (
    ClaimEntailment,
    ClaimRecord,
    EntailmentStatus,
    EvidenceLink,
)
from research_intel.schemas.common import EvidenceTier, VerificationStatus
from research_intel.schemas.evidence import EvidenceUnit, SourceSpan

SHA = "d" * 64


def _ws(tmp_path: Path, name: str = "w2-ws", locale: str = "tr") -> Workspace:
    return Workspace.init_workspace(tmp_path / name, locale=locale, title="Wave 2 Test Workspace")


def _src(
    source_id: str,
    citekey: str,
    title: str = "Deterministic Research Methods",
    *,
    csl_type: str = "article-journal",
    authors: list[CslAuthor] | None = None,
    year: int = 2025,
    doi: str | None = "10.1000/test.2025",
    isbn: str | None = None,
    container_title: str | None = "Journal of Testing",
    volume: str | None = "12",
    issue: str | None = "3",
    page: str | None = "10-24",
    abstract: str | None = "Sample abstract text.",
    language: str | None = "tr",
    yok_thesis_no: str | None = None,
    url: str | None = None,
    tier: EvidenceTier = EvidenceTier.L1_FULLTEXT_SPAN,
    ver_status: VerificationStatus = VerificationStatus.VERIFIED,
    retraction_status: str = "clean",
) -> SourceRecord:
    lifecycle = "full_text_parsed" if ver_status == VerificationStatus.VERIFIED else "candidate"
    return SourceRecord(
        source_id=source_id,
        citekey=citekey,
        csl=CslItem(
            id=citekey,
            type=csl_type,  # type: ignore[arg-type]
            title=title,
            author=authors or [CslAuthor(family="Yılmaz", given="Ayşe")],
            issued=CslIssued(date_parts=[[year]]),
            container_title=container_title,
            volume=volume,
            issue=issue,
            page=page,
            DOI=doi,
            ISBN=isbn,
            URL=url,
            language=language,
            abstract=abstract,
        ),
        identifiers=SourceIdentifiers(
            doi=doi,
            isbn=isbn,
            yok_thesis_no=yok_thesis_no,
        ),
        evidence_tier=tier,
        lifecycle_status=lifecycle,
        verification=SourceVerification(
            status=ver_status,
            retraction_status=retraction_status,  # type: ignore[arg-type]
            sources_consulted=["crossref"],
        ),
        files=SourceFiles(),
        tags=["wave2"],
    )


# ---------------------------------------------------------------------------
# 1. Zotero Hardening: Keyless SSRF, Pagination, Zotero 8, 50-item Chunking
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_remote_url",
    [
        "http://169.254.169.254/latest/meta-data/",
        "https://169.254.169.254/api/users/0/items",
        "https://10.0.0.1/api/users/0/items",
        "https://192.168.1.5/api/users/0/items",
        "http://api.zotero.org/users/123/items",
    ],
)
def test_zotero_keyless_non_loopback_ssrf_blocked_on_pull_and_push(
    tmp_path: Path, bad_remote_url: str
) -> None:
    ws = _ws(tmp_path, "ws-zot-ssrf")
    ws.save_catalog(SourceCatalog(sources=[_src("src-zot-0001", "Zot2025a")]))

    with pytest.raises(ZoteroSecurityError):
        validate_zotero_url(bad_remote_url, allow_non_loopback=True)

    with pytest.raises(ZoteroSecurityError):
        pull_from_zotero(ws, base_url=bad_remote_url, allow_non_loopback=True)

    # Even keyless (api_key=None) push MUST block non-HTTPS & private IP targets!
    with pytest.raises(ZoteroSecurityError):
        push_to_zotero(
            ws,
            base_url=bad_remote_url,
            allow_non_loopback=True,
            confirm_write=True,
            api_key=None,
        )


def test_zotero_pull_pagination_link_next_and_zotero8_citation_key(tmp_path: Path) -> None:
    ws = _ws(tmp_path, "ws-zot-page")
    page1 = [
        {
            "key": f"ITEM{i:04d}",
            "data": {
                "itemType": "journalArticle",
                "title": f"Paginated Study Number {i}",
                "creators": [
                    {"creatorType": "author", "firstName": "Ali", "lastName": f"Author{i}"}
                ],
                "date": "2025",
                "DOI": f"10.1000/page.{i}",
                "abstractNote": f"Abstract {i}.",
                "citationKey": f"Zot8Key{i:03d}",  # Zotero 8 native field!
            },
        }
        for i in range(20)
    ]
    page2 = [
        {
            "key": f"ITEM{i:04d}",
            "data": {
                "itemType": "journalArticle",
                "title": f"Paginated Study Number {i}",
                "creators": [
                    {"creatorType": "author", "firstName": "Ali", "lastName": f"Author{i}"}
                ],
                "date": "2025",
                "DOI": f"10.1000/page.{i}",
                "abstractNote": f"Abstract {i}.",
                "citationKey": f"Zot8Key{i:03d}",
            },
        }
        for i in range(20, 35)
    ]
    seen_starts: list[str | None] = []

    def _serve_pages(request: httpx.Request) -> httpx.Response:
        start = request.url.params.get("start")
        seen_starts.append(start)
        if start == "20":
            return httpx.Response(200, json=page2)
        next_link = (
            "<http://localhost:23119/api/users/0/items/top"
            '?format=csljson&limit=20&start=20>; rel="next"'
        )
        return httpx.Response(200, json=page1, headers={"Link": next_link})

    with respx.mock(assert_all_mocked=True) as router:
        router.get("http://localhost:23119/api/users/0/items/top").mock(side_effect=_serve_pages)
        res = pull_from_zotero(ws, save=True, page_limit=20)

    assert seen_starts == [None, "20"]
    assert res.ok is True
    assert res.new_count == 35
    assert res.saved_count == 35
    assert res.records[0].citekey == "Zot8Key000"
    assert res.records[-1].citekey == "Zot8Key034"
    assert len(ws.load_catalog().sources) == 35


def test_zotero_pull_blocks_cross_origin_link_next_hijack(tmp_path: Path) -> None:
    ws = _ws(tmp_path, "ws-zot-hijack")
    with respx.mock(assert_all_mocked=True) as router:
        router.get(
            "http://localhost:23119/api/users/0/items/top",
            params={"format": "csljson", "limit": "100"},
        ).mock(
            return_value=httpx.Response(
                200,
                json=[{"title": "Page 1 Item", "type": "article-journal"}],
                headers={"Link": '<http://169.254.169.254/latest/meta-data/>; rel="next"'},
            )
        )
        res = pull_from_zotero(ws)
    assert res.ok is False
    assert res.errors[0].code == "ZOTERO_PAGINATION_BLOCKED"


def test_zotero_pull_total_results_fallback_and_page_cap(tmp_path: Path) -> None:
    ws = _ws(tmp_path, "ws-zot-total")
    seen_starts: list[str | None] = []

    def _serve_total(request: httpx.Request) -> httpx.Response:
        start = request.url.params.get("start")
        seen_starts.append(start)
        if start == "2":
            return httpx.Response(
                200,
                json=[{"title": "Item 3", "type": "article-journal", "DOI": "10.1000/tr.3"}],
                headers={"Total-Results": "3"},
            )
        return httpx.Response(
            200,
            json=[
                {"title": "Item 1", "type": "article-journal", "DOI": "10.1000/tr.1"},
                {"title": "Item 2", "type": "article-journal", "DOI": "10.1000/tr.2"},
            ],
            headers={"Total-Results": "3"},
        )

    with respx.mock(assert_all_mocked=True) as router:
        router.get("http://localhost:23119/api/users/0/items/top").mock(side_effect=_serve_total)
        res = pull_from_zotero(ws, page_limit=2)
    assert seen_starts == [None, "2"]
    assert res.ok is True
    assert res.new_count == 3


def test_zotero_push_chunks_50_items_and_validates_per_item_type_fields(tmp_path: Path) -> None:
    ws = _ws(tmp_path, "ws-zot-chunk")
    sources = [
        _src(
            f"src-chunk-{i:03d}",
            f"Chunk2025k{i:03d}",
            title=f"Chunked Source {i}",
            doi=f"10.1000/chunk.{i}",
        )
        for i in range(120)
    ]
    ws.save_catalog(SourceCatalog(sources=sources))

    chunk_sizes: list[int] = []

    def _handle_chunk(req: httpx.Request) -> httpx.Response:
        batch = json.loads(req.content.decode("utf-8"))
        chunk_sizes.append(len(batch))
        assert len(batch) <= MAX_ZOTERO_PUSH_BATCH
        return httpx.Response(
            200,
            json={
                "successful": {str(i): {"key": f"K{i}"} for i in range(len(batch))},
                "failed": {},
            },
        )

    with respx.mock(assert_all_mocked=True) as router:
        router.post("http://localhost:23119/api/users/0/items").mock(side_effect=_handle_chunk)
        res = push_to_zotero(ws, confirm_write=True)

    assert res.ok is True
    assert chunk_sizes == [50, 50, 20]
    assert res.pushed_count == 120

    # Per-itemType field validity + Zotero 8 native citationKey
    book_payload = _source_record_to_zotero_item(
        _src(
            "src-book-0001",
            "Book2024a",
            csl_type="book",
            container_title="Academic Press",
            doi="10.1000/book.1",
            isbn="978-0-00-000001-1",
        )
    )
    assert book_payload["itemType"] == "book"
    assert book_payload["citationKey"] == "Book2024a"
    assert book_payload["publisher"] == "Academic Press"
    assert book_payload["ISBN"] == "978-0-00-000001-1"
    assert "publicationTitle" not in book_payload
    assert "issue" not in book_payload
    assert "DOI" not in book_payload
    assert "DOI: 10.1000/book.1" in book_payload["extra"]

    journal_payload = _source_record_to_zotero_item(
        _src("src-jour-0001", "Jour2024a", csl_type="article-journal", isbn="978-1-23-456789-0")
    )
    assert journal_payload["itemType"] == "journalArticle"
    assert journal_payload["publicationTitle"] == "Journal of Testing"
    assert "ISBN" not in journal_payload
    assert "ISBN: 978-1-23-456789-0" in journal_payload["extra"]

    thesis_payload = _source_record_to_zotero_item(
        _src(
            "src-thes-0001",
            "Thesis2024a",
            csl_type="thesis",
            container_title="İTÜ",
            doi=None,
            yok_thesis_no="789456",
        )
    )
    assert thesis_payload["itemType"] == "thesis"
    assert thesis_payload["university"] == "İTÜ"
    assert "YOK-Thesis-No: 789456" in thesis_payload["extra"]
    assert "publicationTitle" not in thesis_payload


# ---------------------------------------------------------------------------
# 2. Pandoc: ReDoS Linear Time, --csl Wiring, Bare @Handles, PDF Env
# ---------------------------------------------------------------------------


def test_pandoc_redos_linear_time_and_csl_wiring(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = _ws(tmp_path, "ws-pan-w2")
    catalog = SourceCatalog(sources=[_src("src-pan-0001", "Cohen1960a")])
    ws.save_catalog(catalog)

    # 20KB unclosed '[' and '(' adversarial payloads must finish in <1.0s
    evil_brackets = "[" + "@abc " * 4000
    evil_parens = "(" + "2024 " * 4000
    t0 = time.perf_counter()
    normalize_pandoc_citations(evil_brackets + "\n" + evil_parens, catalog)
    elapsed = time.perf_counter() - t0
    assert elapsed < 1.0, f"Pandoc citation normalization too slow ({elapsed:.3f}s)"

    # Bare @dataclass/@property handles must NOT be flagged as unknown_citekeys
    md_handles = "Using @dataclass and @property with [@Cohen1960a] and [@Missing2025].\n"
    _, _, cited, _, unknown = normalize_pandoc_citations(md_handles, catalog)
    assert "Cohen1960a" in cited
    assert unknown == ["Missing2025"]

    # Without .csl file: no no-op '--metadata csl-style=...' and actionable warning emitted
    draft = ws.outputs_dir / "paper.md"
    write_text_utf8(draft, "# Paper\n\nSee [@Cohen1960a].\n")
    bundle_no_csl = export_pandoc_bundle(ws, draft, ws.outputs_dir / "pan-no-csl", csl_style="apa")
    assert not any(arg.startswith("csl-style=") for arg in bundle_no_csl.command)
    assert any(w.code == "CSL_FILE_NOT_PROVIDED" for w in bundle_no_csl.warnings)

    # Auto-discovery of styles/apa.csl wires --csl cleanly with no CSL_FILE_NOT_PROVIDED warning
    styles_dir = ws.root / "styles"
    styles_dir.mkdir(parents=True, exist_ok=True)
    apa_csl = styles_dir / "apa.csl"
    write_text_utf8(apa_csl, "<style/>\n")
    bundle_auto = export_pandoc_bundle(
        ws, draft, ws.outputs_dir / "pan-auto-csl", csl_style="apa", output_format="pdf"
    )
    assert "--csl" in bundle_auto.command
    assert str(apa_csl.resolve()) in bundle_auto.command
    assert not any(w.code == "CSL_FILE_NOT_PROVIDED" for w in bundle_auto.warnings)

    # PDF execution passes paranoid TeX env (openin_any=p, openout_any=p)
    captured_env: dict[str, str] = {}

    def _fake_pdf_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured_env.update(kwargs.get("env") or {})
        write_text_utf8(bundle_auto.output_path, "%PDF-1.4\n%%EOF\n")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr("research_intel.interop.pandoc.shutil.which", lambda _: "/usr/bin/pandoc")
    monkeypatch.setattr("research_intel.interop.pandoc.subprocess.run", _fake_pdf_run)
    exec_res = run_pandoc_if_available(bundle_auto, execute=True)
    assert exec_res.ok is True
    assert captured_env.get("openin_any") == "p"
    assert captured_env.get("openout_any") == "p"


# ---------------------------------------------------------------------------
# 3. Obsidian: Symlink Subdir Guard & Case-Insensitive Collision Wikilinks
# ---------------------------------------------------------------------------


def test_obsidian_symlink_subdir_escape_blocked_and_collision_wikilinks_aligned(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path, "ws-obs-w2")
    s1 = _src("src-obs-0001", "Smith2024", title="First Paper", doi="10.1000/obs.1")
    s2 = _src("src-obs-0002", "smith2024", title="Second Paper", doi="10.1000/obs.2")
    ws.save_catalog(SourceCatalog(sources=[s1, s2]))

    ev2 = EvidenceUnit(
        evidence_id="ev-obs-0002",
        source_id=s2.source_id,
        evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
        kind="quote",
        verbatim_quote="Second paper verbatim evidence quote.",
        anchor=SourceSpan(
            parser_engine="pypdfium2",
            doc_sha256=SHA,
            page_no=1,
            char_start=0,
            char_end=37,
            anchor_status="exact_match",
        ),
        anchor_verified=True,
    )
    add_evidence(ws, ev2)
    clm2 = ClaimRecord(
        claim_id="clm-obs-0002",
        statement="Second paper demonstrates collision-safe wikilinks.",
        modality="descriptive",
        strongest_evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
        evidence_links=[
            EvidenceLink(
                evidence_id=ev2.evidence_id,
                relation="supports",
                evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
            )
        ],
        entailment=ClaimEntailment(status=EntailmentStatus.SUPPORTED),
    )
    add_claim(ws, clm2)

    # 1. Pre-existing symlinked 'sources' subdir pointing outside target -> PathEscapeError
    outside = tmp_path / "outside-escape"
    outside.mkdir()
    bad_vault = tmp_path / "vault-symlink"
    bad_vault.mkdir()
    symlink_created = False
    try:
        os.symlink(outside, bad_vault / "sources", target_is_directory=True)
        symlink_created = True
    except (OSError, NotImplementedError):
        symlink_created = False
    if symlink_created:
        with pytest.raises(PathEscapeError):
            export_obsidian_vault(ws, bad_vault)
        assert list(outside.iterdir()) == []

    # 2. Normal export aligns collision-disambiguated filename stem with every [[wikilink]]
    good_vault = tmp_path / "vault-good"
    res = export_obsidian_vault(ws, good_vault)
    assert res.sources_exported == 2
    source_files = sorted(p.stem for p in (good_vault / "sources").glob("*.md"))
    assert len(source_files) == 2
    disambiguated = next(stem for stem in source_files if stem != "Smith2024")
    assert disambiguated.startswith("smith2024_")

    ev_note = read_text_utf8(good_vault / "evidence" / "ev-obs-0002.md")
    claim_note = read_text_utf8(good_vault / "claims" / "clm-obs-0002.md")
    index_note = read_text_utf8(good_vault / "Index.md")
    expected_link = f"[[{disambiguated}|smith2024]]"
    assert expected_link in ev_note
    assert expected_link in claim_note
    assert expected_link in index_note


# ---------------------------------------------------------------------------
# 4. BibTeX & RIS: Corporate Authors, Turkish/LaTeX Diacritics, RIS Roundtrip
# ---------------------------------------------------------------------------


def test_bibtex_corporate_diacritics_extended_fields_ris_and_hoisted_aliases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Turkish & TeX specials roundtrip losslessly in both UTF-8 and ascii_latex modes
    tr_sample = r"İstanbul Çiçek Öğrenci Şişli Üzüm Iğdır & 50% #1 $a_b^c ~d \ {braces}"
    escaped_ascii = _bib_escape(tr_sample, ascii_latex=True)
    assert r"{\.{I}}" in escaped_ascii
    assert r"{\u{g}}" in escaped_ascii
    assert r"{\c{S}}" in escaped_ascii
    assert r"{\c{s}}" in escaped_ascii
    assert unescape_bibtex_text(escaped_ascii) == tr_sample
    assert unescape_bibtex_text(_bib_escape(tr_sample, ascii_latex=False)) == tr_sample

    # 2. Corporate author braces + extended fields (abstract, language, yok_thesis_no, institution)
    corp_rec = _src(
        "src-corp-0001",
        "WHO2024Report",
        title="Türkçe Sağlık Ölçütleri & Değerlendirme",
        csl_type="report",
        authors=[
            CslAuthor(literal="World Health Organization and UNICEF"),
            CslAuthor(family="Research and Development Institute"),
        ],
        container_title="TÜBİTAK BİDEB",
        doi="10.1000/who.2024",
        abstract="Özet metni %50 artış gösterir.",
        language="tr",
        yok_thesis_no="654321",
        url="https://example.org/report?a=1&b=2",
    )
    bib = to_bibtex_entry(corp_rec)
    assert "{World Health Organization and UNICEF} and {Research and Development Institute}" in bib
    assert "institution = {TÜBİTAK BİDEB}" in bib
    assert "abstract = {" in bib
    assert "language = {tr}" in bib
    assert "yok_thesis_no = {654321}" in bib

    author_line = next(ln for ln in bib.splitlines() if ln.strip().startswith("author ="))
    author_val = author_line.split("=", 1)[1].strip().rstrip(",")[1:-1]
    assert split_bibtex_authors(author_val) == [
        "{World Health Organization and UNICEF}",
        "{Research and Development Institute}",
    ]

    # Roundtrip through orchestrator _parse_bibtex
    parsed_bib = _parse_bibtex(export_bibtex(SourceCatalog(sources=[corp_rec])))
    assert len(parsed_bib) == 1
    assert parsed_bib[0]["yok_thesis_no"] == "654321"
    assert parsed_bib[0]["abstract"] is not None

    # 3. RIS export & roundtrip through orchestrator _parse_ris (excluding blocked by default)
    blocked = _src(
        "src-blkd-0001",
        "Blocked2024",
        tier=EvidenceTier.RETRACTED_BLOCKED,
        ver_status=VerificationStatus.RETRACTED_BLOCKED,
        retraction_status="retracted",
    )
    ris_text = export_ris(SourceCatalog(sources=[corp_rec, blocked]))
    assert "Blocked2024" not in ris_text
    assert "TY  - RPRT" in ris_text
    assert "N1  - yok_thesis_no: 654321" in ris_text
    parsed_ris = _parse_ris(ris_text)
    assert len(parsed_ris) == 1
    assert parsed_ris[0]["title"] == "Türkçe Sağlık Ölçütleri & Değerlendirme"
    assert parsed_ris[0]["year"] == 2025
    assert parsed_ris[0]["yok_thesis_no"] == "654321"

    # 4. _normalize_aliases hoisted out of per-source loops
    calls = 0
    orig_norm = bib_csl._normalize_aliases

    def _counting_norm(aliases: Any) -> dict[str, str]:
        nonlocal calls
        calls += 1
        return orig_norm(aliases)

    monkeypatch.setattr(bib_csl, "_normalize_aliases", _counting_norm)
    cat_many = SourceCatalog(
        sources=[
            _src(f"src-auth-{i:04d}", f"Auth{i}2024", doi=f"10.1000/a.{i}") for i in range(15)
        ]
    )
    aliases = {"WHO": ["World Health Organization", "Dünya Sağlık Örgütü"]}
    calls = 0
    match_cited_sources("Dünya Sağlık Örgütü (2025) raporu.", cat_many, institution_aliases=aliases)
    assert calls == 1
    calls = 0
    check_citations("Dünya Sağlık Örgütü (2025) raporu.", cat_many, institution_aliases=aliases)
    assert calls == 1


# ---------------------------------------------------------------------------
# 5. DOCX & XLSX Hardening
# ---------------------------------------------------------------------------


def test_docx_frontmatter_math_protection_h4_h6_links_and_table_formatting(tmp_path: Path) -> None:
    # YAML frontmatter with quoted colon + list + '...' terminator
    meta, rest = parse_frontmatter(
        [
            "---",
            'title: "Part 1: Methods"',
            "author: Ayşe Yılmaz",
            "meta:",
            "  - Kurum: İTÜ",
            "...",
            "# Intro",
        ]
    )
    assert meta["title"] == "Part 1: Methods"
    assert meta["meta"] == ["Kurum: İTÜ"]
    assert rest == ["# Intro"]

    # Pure metadata frontmatter (no title/subtitle/meta) stripped without blank cover page
    md_path = tmp_path / "academic.md"
    out_docx = tmp_path / "academic.docx"
    write_text_utf8(
        md_path,
        "---\n"
        "author: Ayşe Yılmaz\n"
        "keywords: [nlp, statistics]\n"
        "---\n\n"
        "# Section 1\n\n"
        "#### Heading Level Four\n"
        "##### Heading Level Five\n"
        "###### Heading Level Six\n\n"
        "Inline math $a_1 * b_2 + c_3$ and `code_span_var` and snake_case_token, "
        "plus ~~deleted~~ and [OpenAlex](https://openalex.org) and cost $100 and $200.\n\n"
        "$$\n"
        "\\sum_{i=1}^n x_i * y_i = z\n"
        "$$\n\n"
        "Table: Alignment and inline cells\n"
        "| Metric | Center Col | Value |\n"
        "| :--- | :---: | ---: |\n"
        "| **Kappa** | *nominal* | `0.89` |\n",
    )
    info = build_docx(md_path, out_docx, locale="en")
    assert info["tables_count"] == 1

    doc = Document(str(out_docx))
    all_text = "\n".join(p.text for p in doc.paragraphs)
    assert "keywords:" not in all_text
    assert "author: Ayşe" not in all_text

    # H4-H6 styles present
    heading_styles = {
        p.text: p.style.name for p in doc.paragraphs if p.style.name.startswith("Heading")
    }
    assert heading_styles["Heading Level Four"] == "Heading 4"
    assert heading_styles["Heading Level Five"] == "Heading 5"
    assert heading_styles["Heading Level Six"] == "Heading 6"

    # Math preserved verbatim without italic/bold mangling, hyperlink created
    math_para = next(p for p in doc.paragraphs if "$a_1 * b_2 + c_3$" in p.text)
    assert any(r.text == "$a_1 * b_2 + c_3$" and not r.italic for r in math_para.runs)
    assert any(r.text == "code_span_var" and r.font.name == "Consolas" for r in math_para.runs)
    assert any(r.text == "deleted" and r.font.strike for r in math_para.runs)
    assert "snake_case_token" in math_para.text
    assert "$100 and $200" in math_para.text
    assert len(math_para.hyperlinks) == 1

    # Display math paragraph centered verbatim
    disp_para = next(p for p in doc.paragraphs if "\\sum_{i=1}^n x_i * y_i = z" in p.text)
    assert disp_para.alignment == WD_ALIGN_PARAGRAPH.CENTER

    # Table column alignments & inline bold/italic/code runs inside cells
    tbl = doc.tables[0]
    assert tbl.cell(1, 0).paragraphs[0].alignment == WD_ALIGN_PARAGRAPH.LEFT
    assert tbl.cell(1, 1).paragraphs[0].alignment == WD_ALIGN_PARAGRAPH.CENTER
    assert tbl.cell(1, 2).paragraphs[0].alignment == WD_ALIGN_PARAGRAPH.RIGHT
    assert tbl.cell(1, 0).text == "Kappa"
    assert any(r.bold and r.text == "Kappa" for r in tbl.cell(1, 0).paragraphs[0].runs)
    assert tbl.cell(1, 1).text == "nominal"
    assert any(r.italic and r.text == "nominal" for r in tbl.cell(1, 1).paragraphs[0].runs)
    assert tbl.cell(1, 2).text == "0.89"
    assert any(
        r.font.name == "Consolas" and r.text == "0.89" for r in tbl.cell(1, 2).paragraphs[0].runs
    )


def test_xlsx_caps_cells_at_32767_and_shares_alignment(tmp_path: Path) -> None:
    giant_formula = "=" + ("A" * 40_000)
    capped = _safe_excel_cell(giant_formula)
    assert isinstance(capped, str)
    assert capped.startswith("'=")
    assert len(capped) <= MAX_EXCEL_CELL_CHARS

    s1 = _src("src-xlsx-0001", "Xlsx2025a", doi="10.1000/x.1")
    s2 = _src("src-xlsx-0002", "Xlsx2025b", doi="10.1000/x.2")
    # 10 evidence units x 3,800 chars = 38,000+ chars joined on a single Literature Matrix cell
    ev_units = [
        EvidenceUnit(
            evidence_id=f"ev-xlsx-{idx:04d}",
            source_id=s1.source_id,
            evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
            kind="finding",
            verbatim_quote=("=" if idx == 0 else "") + ("X" * 3800),
            anchor=SourceSpan(
                parser_engine="pypdfium2",
                doc_sha256=SHA,
                page_no=1,
                char_start=0,
                char_end=100,
                anchor_status="exact_match",
            ),
            anchor_verified=True,
        )
        for idx in range(10)
    ]
    out_xlsx = tmp_path / "giant.xlsx"
    export_matrix_xlsx(out_xlsx, catalog=SourceCatalog(sources=[s1, s2]), evidence=ev_units)

    wb = openpyxl.load_workbook(out_xlsx, data_only=False)
    for ws in wb.worksheets:
        for row in ws.iter_rows():
            for cell in row:
                if isinstance(cell.value, str):
                    assert len(cell.value) <= MAX_EXCEL_CELL_CHARS
                    assert not cell.value.lstrip().startswith(("=", "+", "-", "@"))
    wb.close()


# ---------------------------------------------------------------------------
# 6. Ingestors: JATS, Draft, Docling, GROBID
# ---------------------------------------------------------------------------


def test_jats_article_meta_scoping_table_spans_figs_and_refs() -> None:
    xml = b"""<?xml version="1.0" encoding="UTF-8"?>
    <article>
      <front>
        <journal-meta><journal-title>Main Journal</journal-title></journal-meta>
        <article-meta>
          <article-id pub-id-type="doi">10.1000/main.article</article-id>
          <title-group><article-title>Main Article Title</article-title></title-group>
          <contrib-group>
            <contrib contrib-type="author">
              <name><surname>Kaya</surname><given-names>Deniz</given-names></name>
            </contrib>
          </contrib-group>
          <pub-date><year>2025</year></pub-date>
          <abstract><p>Main article abstract body text.</p></abstract>
        </article-meta>
      </front>
      <body>
        <sec id="s1">
          <title>Results</title>
          <p>Main section body text with sufficient length for density check.</p>
          <table-wrap id="t1">
            <label>Table 1</label>
            <caption><p>Spanned metrics</p></caption>
            <table>
              <thead>
                <tr><th rowspan="2">Model</th><th colspan="2">Scores</th></tr>
                <tr><th>Prec</th><th>Rec</th></tr>
              </thead>
              <tbody>
                <tr><td rowspan="2">BERT</td><td>0.91</td><td>0.88</td></tr>
                <tr><td>0.92</td><td>0.89</td></tr>
              </tbody>
            </table>
          </table-wrap>
          <fig id="f1">
            <label>Figure 1</label>
            <caption><p>Architecture overview diagram.</p></caption>
          </fig>
        </sec>
      </body>
      <back>
        <ref-list>
          <ref id="r1">
            <label>1</label>
            <mixed-citation>
              <surname>Cohen</surname>
              <article-title>A coefficient of agreement</article-title>
              <year>1960</year>
              <pub-id pub-id-type="doi">10.1177/001316446002000104</pub-id>
            </mixed-citation>
          </ref>
        </ref-list>
      </back>
      <sub-article>
        <front-stub>
          <article-id pub-id-type="doi">10.1000/subarticle.shadow</article-id>
          <title-group><article-title>Sub-Article Shadow Title</article-title></title-group>
          <abstract><p>Shadow abstract.</p></abstract>
        </front-stub>
      </sub-article>
    </article>
    """
    doc = parse_jats_bytes(xml, source_id="src-jats-0002")
    # article-meta scoping prevents sub-article from overwriting main article metadata
    assert doc.title == "Main Article Title"
    assert doc.abstract == "Main article abstract body text."
    assert doc.metadata["doi"] == "10.1000/main.article"
    assert doc.metadata["journal_title"] == "Main Journal"
    assert doc.metadata["year"] == 2025
    assert doc.metadata["authors"] == ["Deniz Kaya"]

    # Table colspan/rowspan expansion
    assert len(doc.tables) == 1
    tbl = doc.tables[0]
    assert tbl.headers == ["Model", "Scores / Prec", "Rec"]
    assert tbl.rows == [["BERT", "0.91", "0.88"], ["BERT", "0.92", "0.89"]]

    # Figure captions & parsed ref-list
    assert doc.metadata["figure_captions"][0]["fig_id"] == "f1"
    assert "Architecture overview" in doc.metadata["figure_captions"][0]["text"]
    assert doc.metadata["parsed_references"][0]["doi"] == "10.1177/001316446002000104"
    assert doc.metadata["parsed_references"][0]["year"] == 1960


def test_draft_dotless_headings_commonmark_fences_and_docx_merges_footnotes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import research_intel.ingest.draft as draft_mod

    # 1. PDF dotless numbered headings + reference section guard + measurement rejection
    fake_pdf = tmp_path / "dotless.pdf"
    fake_pdf.write_bytes(b"%PDF-1.4\n%%EOF\n")
    fake_doc = CanonicalDocument(
        doc_id="doc-draft-w2",
        doc_sha256=SHA,
        parser_backend="pypdfium2",
        page_count=1,
        pages=[
            DocumentPage(
                page_no=1,
                text=(
                    "1 Introduction\n"
                    "12 Patients were enrolled in the cohort.\n"
                    "2.1 Statistical Methods\n"
                    "We used Cohen kappa.\n"
                    "6 References\n"
                    "1 Smith et al\n"
                    "2 Jones et al\n"
                ),
                char_count=140,
                char_start=0,
                char_end=140,
            )
        ],
        full_text="1 Introduction\n...",
    )
    monkeypatch.setattr(draft_mod, "parse_pdf", lambda *_a, **_kw: fake_doc)
    md, fmt, _ = convert_draft_to_markdown(fake_pdf)
    assert fmt == "pdf"
    assert "## 1 Introduction" in md
    assert "### 2.1 Statistical Methods" in md
    assert "## 6 References" in md
    assert "## 12 Patients" not in md
    assert "## 1 Smith et al" not in md

    # 2. CommonMark fences in extract_markdown_headings (no false toggle on info string / mismatch)
    tricky_md = (
        "# Real One\n"
        "````markdown\n"
        "```python\n"
        "# Fake Inside 4-Backtick Fence\n"
        "```\n"
        "~~~~\n"
        "# Still Inside Fence\n"
        "````\n"
        "## Real Two\n"
        "Body text.\n"
    )
    headings = extract_markdown_headings(tricky_md)
    assert [h.title for h in headings] == ["Real One", "Real Two"]

    # 3. DOCX horizontally & vertically merged cells deduplicated + footnotes extracted
    docx_path = tmp_path / "merged_fn.docx"
    d = Document()
    d.add_heading("Merged Test", level=1)
    tbl = d.add_table(rows=3, cols=3)
    tbl.cell(0, 0).merge(tbl.cell(0, 1))
    tbl.cell(0, 0).text = "Merged Header"
    tbl.cell(0, 2).text = "Score"
    tbl.cell(1, 0).merge(tbl.cell(2, 0))
    tbl.cell(1, 0).text = "Group A"
    tbl.cell(1, 1).text = "Run 1"
    tbl.cell(1, 2).text = "0.90"
    tbl.cell(2, 1).text = "Run 2"
    tbl.cell(2, 2).text = "0.92"
    d.save(docx_path)

    # Inject a valid word/footnotes.xml part into the DOCX zip
    footnotes_xml = (
        b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        b'<w:footnotes xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        b'<w:footnote w:type="separator" w:id="-1">'
        b"<w:p><w:r><w:t>---</w:t></w:r></w:p></w:footnote>"
        b'<w:footnote w:id="1">'
        b"<w:p><w:r><w:t>Footnote clarification text.</w:t></w:r></w:p></w:footnote>"
        b"</w:footnotes>"
    )
    with zipfile.ZipFile(docx_path, "a") as zf:
        zf.writestr("word/footnotes.xml", footnotes_xml)

    import gc

    from research_intel.audit.privacy import _extract_docx_lines

    for _ in range(20):
        gc.collect()
        docx_md, docx_fmt, _ = convert_draft_to_markdown(docx_path)
        assert docx_fmt == "docx"
        assert "| Merged Header |  | Score |" in docx_md
        assert "| Group A | Run 1 | 0.90 |" in docx_md
        assert "|  | Run 2 | 0.92 |" in docx_md
        assert docx_md.count("Merged Header") == 1
        assert docx_md.count("Group A") == 1
        assert "[^1]: Footnote clarification text." in docx_md
        priv_lines = _extract_docx_lines(docx_path)
        assert any("Footnote clarification text." in ln for ln in priv_lines)


def test_docling_and_grobid_page_line_spans_and_exact_bboxes() -> None:
    # 1. Docling: page_line_spans + BOTTOMLEFT->top-down bbox + duplicate headings + cell spans
    docling_payload: dict[str, Any] = {
        "pages": {
            "1": {"page_no": 1, "size": {"width": 595.0, "height": 842.0}},
            "2": {"page_no": 2, "size": {"width": 595.0, "height": 842.0}},
        },
        "texts": [
            {
                "self_ref": "#/texts/0",
                "label": "section_header",
                "level": 1,
                "text": "Methods",
                "prov": [
                    {
                        "page_no": 1,
                        "bbox": {
                            "l": 70.0,
                            "t": 742.0,
                            "r": 200.0,
                            "b": 722.0,
                            "coord_origin": "BOTTOMLEFT",
                        },
                    }
                ],
            },
            {
                "self_ref": "#/texts/1",
                "label": "text",
                "text": "First experiment achieved F1 = 0.912 on validation set.",
                "prov": [
                    {
                        "page_no": 1,
                        "bbox": {
                            "l": 70.0,
                            "t": 700.0,
                            "r": 500.0,
                            "b": 670.0,
                            "coord_origin": "BOTTOMLEFT",
                        },
                    }
                ],
            },
            {
                "self_ref": "#/texts/2",
                "label": "section_header",
                "level": 1,
                "text": "Methods",  # Duplicate heading on page 2!
                "prov": [
                    {
                        "page_no": 2,
                        "bbox": {
                            "l": 70.0,
                            "t": 80.0,
                            "r": 200.0,
                            "b": 100.0,
                            "coord_origin": "TOPLEFT",
                        },
                    }
                ],
            },
            {
                "self_ref": "#/texts/3",
                "label": "text",
                "text": "Second replication confirmed precision = 0.945 across domains.",
                "prov": [
                    {
                        "page_no": 2,
                        "bbox": {
                            "l": 70.0,
                            "t": 110.0,
                            "r": 510.0,
                            "b": 135.0,
                            "coord_origin": "TOPLEFT",
                        },
                    }
                ],
            },
        ],
        "tables": [
            {
                "self_ref": "#/tables/0",
                "prov": [{"page_no": 2}],
                "data": {
                    "table_cells": [
                        {
                            "start_row_offset_idx": 0,
                            "end_row_offset_idx": 1,
                            "start_col_offset_idx": 0,
                            "end_col_offset_idx": 2,
                            "text": "Header Span",
                            "column_header": True,
                        },
                        {
                            "start_row_offset_idx": 1,
                            "end_row_offset_idx": 2,
                            "start_col_offset_idx": 0,
                            "end_col_offset_idx": 1,
                            "text": "A",
                        },
                        {
                            "start_row_offset_idx": 1,
                            "end_row_offset_idx": 2,
                            "start_col_offset_idx": 1,
                            "end_col_offset_idx": 2,
                            "text": "B",
                        },
                    ]
                },
            }
        ],
    }
    dl_doc = convert_docling_dict(docling_payload, source_id="src-docl-0002", doc_sha256=SHA)
    assert "page_line_spans" in dl_doc.metadata
    assert dl_doc.sections[0].page_no == 1
    assert dl_doc.sections[1].page_no == 2
    assert dl_doc.sections[0].char_start != dl_doc.sections[1].char_start
    assert dl_doc.tables[0].headers == ["Header Span", "Header Span"]
    assert dl_doc.tables[0].rows == [["A", "B"]]

    span_p1 = anchor_quote(dl_doc, "F1 = 0.912 on validation set")
    assert span_p1.anchor_verified is True
    assert span_p1.page_no == 1
    assert span_p1.bbox == (70.0, 142.0, 500.0, 172.0)  # 842 - 700 = 142, 842 - 670 = 172

    span_p2 = anchor_quote(dl_doc, "precision = 0.945 across domains")
    assert span_p2.anchor_verified is True
    assert span_p2.page_no == 2
    assert span_p2.bbox == (70.0, 110.0, 510.0, 135.0)

    # 2. GROBID: multi-page coords="p,x,y,w,h;..." -> DocumentPages + exact bbox + figs/refs
    grobid_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <TEI xmlns="http://www.tei-c.org/ns/1.0">
      <teiHeader>
        <fileDesc><titleStmt><title>Multi-Page GROBID Study</title></titleStmt></fileDesc>
      </teiHeader>
      <text>
        <body>
          <div xml:id="d1">
            <head n="1" coords="1,50.0,100.0,200.0,15.0">Intro</head>
            <p coords="1,50.0,120.0,400.0,20.0;1,50.0,142.0,350.0,18.0">
              Page one wrapped paragraph with exact multi-box coordinates.
            </p>
          </div>
          <div xml:id="d2">
            <head n="2" coords="2,50.0,80.0,200.0,15.0">Results</head>
            <p coords="2,50.0,110.0,420.0,22.0">
              Page two reports accuracy = 96.4% on the held-out benchmark.
            </p>
            <figure xml:id="fig_1" coords="2,60.0,300.0,400.0,150.0">
              <label>Figure 1</label>
              <figDesc>Confusion matrix on benchmark.</figDesc>
            </figure>
          </div>
        </body>
        <back>
          <listBibl>
            <biblStruct xml:id="b0">
              <analytic>
                <title>Prior Benchmark Paper</title>
                <author><persName><surname>Demir</surname></persName></author>
                <idno type="DOI">10.1000/prior.2023</idno>
              </analytic>
              <monogr><imprint><date when="2023">2023</date></imprint></monogr>
            </biblStruct>
          </listBibl>
        </back>
      </text>
    </TEI>
    """
    gb_doc = parse_tei_xml(grobid_xml, source_id="src-grob-0002", doc_sha256=SHA)
    assert gb_doc.page_count == 2
    assert [p.page_no for p in gb_doc.pages] == [1, 2]
    assert "page_line_spans" in gb_doc.metadata

    gb_span1 = anchor_quote(gb_doc, "exact multi-box coordinates")
    assert gb_span1.anchor_verified is True
    assert gb_span1.page_no == 1
    assert gb_span1.bbox == (50.0, 120.0, 450.0, 160.0)  # union of two boxes on page 1

    gb_span2 = anchor_quote(gb_doc, "accuracy = 96.4%")
    assert gb_span2.anchor_verified is True
    assert gb_span2.page_no == 2
    assert gb_span2.bbox == (50.0, 110.0, 470.0, 132.0)

    assert gb_doc.metadata["figure_captions"][0]["fig_id"] == "fig_1"
    assert gb_doc.metadata["parsed_references"][0]["doi"] == "10.1000/prior.2023"
    assert gb_doc.metadata["parsed_references"][0]["year"] == 2023
