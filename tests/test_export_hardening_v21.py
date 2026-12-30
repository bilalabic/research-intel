"""Comprehensive v2.1 hardening tests for exporters, DOCX/T07, PDF COM/soffice & CLI export hooks.

Covers:
- V21-005 (AUD-010, AUD-006, BUG-06): Excel OOXML formula injection neutralization & atomic_replace.
- V21-018 (AUD-011, AUD-047, AUD-048, AUD-053, CONTRACT-07, XMOD-02): md_to_docx image confinement,
  CommonMark code fences, docx_writer cursor/col_widths/SEQ allowlist/zip-bomb, T07 --template E2E.
- V21-019 (AUD-012, AUD-022, WIN-03, UPG-11): docx_to_pdf.ps1 CRLF/AutomationSecurity/safe-fields/
  -LiteralPath & pdf_render.py mocked Word COM & LibreOffice atomic replace (>=80% coverage).
- V21-023 (AUD-019, AUD-049, BUG-14, XMOD-01, XMOD-06): Turkish İ alias capitalization, verbatim
  DOI/URL & balanced BibTeX escaping, format_citations, --include-blocked, EXPORT_EXTENSION_MODULES.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import types
import zipfile
from pathlib import Path
from typing import Any

import pytest
from docx import Document
from openpyxl import load_workbook

from research_intel.audit.docx_audit import check_docx_report
from research_intel.cli import cmd_export
from research_intel.cli.app import build_parser, clear_parser_cache
from research_intel.cli.app import main as cli_main
from research_intel.core.io_utils import write_text_utf8
from research_intel.core.security import PathEscapeError
from research_intel.core.workspace import Workspace
from research_intel.discovery.orchestrator import _parse_bibtex
from research_intel.export.bib_csl import (
    _bib_escape,
    check_citations,
    export_bibtex,
    format_citations,
    to_bibtex_entry,
)
from research_intel.export.docx_writer import (
    SectionWriter,
    add_seq_field,
    ensure_styles,
    open_template,
)
from research_intel.export.md_to_docx import build_docx
from research_intel.export.pdf_render import (
    convert_with_soffice,
    convert_with_word,
    find_powershell,
    find_soffice,
    read_pdf_page_count,
    render_docx_to_pdf,
    word_script_path,
)
from research_intel.export.xlsx_matrix import export_matrix_xlsx
from research_intel.packs import TUBITAK_2209A_PACK_ID, pack_root, validate_t07_report
from research_intel.schemas import (
    CliEnvelope,
    CslAuthor,
    CslIssued,
    CslItem,
    EvidenceTier,
    EvidenceUnit,
    ExitCode,
    SourceCatalog,
    SourceIdentifiers,
    SourceRecord,
    SourceSpan,
    SourceVerification,
    VerificationStatus,
)
from tests.conftest import make_text_pdf

# 1x1 valid PNG bytes for offline figure embedding tests (0 matplotlib overhead)
TINY_PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
    b"\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82"
)


def _run_cli_json(
    capsys: pytest.CaptureFixture[str], argv: list[str]
) -> tuple[int, dict[str, Any]]:
    code = cli_main(argv)
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    CliEnvelope.model_validate(payload)
    return code, payload


def _make_sample_catalog() -> SourceCatalog:
    verified = SourceRecord(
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
            URL="https://example.org/paper?a=1&b=2%203",
        ),
        identifiers=SourceIdentifiers(doi="10.1177/001316446002000104"),
        evidence_tier=EvidenceTier.L2_ABSTRACT_ONLY,
        lifecycle_status="verified",
        verification=SourceVerification(
            status=VerificationStatus.VERIFIED,
            retraction_status="clean",
            vor_status="vor",
            sources_consulted=["crossref", "openalex"],
        ),
    )
    itu = SourceRecord(
        source_id="src-itu-2024",
        citekey="ITU2024",
        csl=CslItem(
            id="ITU2024",
            type="report",
            title="Araştırma Altyapısı Yıllık Raporu",
            author=[CslAuthor(literal="İstanbul Teknik Üniversitesi")],
            issued=CslIssued(date_parts=[[2024]]),
            container_title="İTÜ Yayınları",
        ),
        evidence_tier=EvidenceTier.L3_METADATA_CITED,
        lifecycle_status="verified",
        verification=SourceVerification(
            status=VerificationStatus.VERIFIED,
            retraction_status="clean",
            vor_status="not_applicable",
            sources_consulted=["manual_hitl"],
        ),
    )
    retracted = SourceRecord(
        source_id="src-ret-2021",
        citekey="Retracted2021",
        csl=CslItem(
            id="Retracted2021",
            type="article-journal",
            title="Retracted Experimental Report",
            author=[CslAuthor(family="Doe", given="Jane")],
            issued=CslIssued(date_parts=[[2021]]),
            DOI="10.1000/ret-2021",
        ),
        identifiers=SourceIdentifiers(doi="10.1000/ret-2021"),
        evidence_tier=EvidenceTier.RETRACTED_BLOCKED,
        lifecycle_status="blocked_retracted",
        verification=SourceVerification(
            status=VerificationStatus.RETRACTED_BLOCKED,
            retraction_status="retracted",
            retraction_reason="Data fabrication",
            sources_consulted=["retraction_watch_offline"],
        ),
    )
    return SourceCatalog(sources=[verified, itu, retracted])


# ---------------------------------------------------------------------------
# 1. V21-005: Excel OOXML Formula Injection Neutralization & Atomic Replace
# ---------------------------------------------------------------------------


def test_v21_005_xlsx_matrix_formula_injection_neutralized_and_atomic(tmp_path: Path) -> None:
    malicious_source = SourceRecord(
        source_id="src-inj-001",
        citekey="Inject2025",
        csl=CslItem(
            id="Inject2025",
            type="article-journal",
            title='=HYPERLINK("http://evil.example","Click")',
            author=[CslAuthor(literal="+CMD|' /C calc'!A0")],
            issued=CslIssued(date_parts=[[2025]]),
            container_title="  =1+1",
        ),
        evidence_tier=EvidenceTier.L2_ABSTRACT_ONLY,
        lifecycle_status="verified",
        verification=SourceVerification(status=VerificationStatus.VERIFIED),
    )
    ev_units = [
        EvidenceUnit(
            evidence_id="ev-inj-001",
            source_id="src-inj-001",
            evidence_tier=EvidenceTier.L2_ABSTRACT_ONLY,
            kind="finding",
            verbatim_quote="=1+1",
            anchor=SourceSpan(
                parser_engine="api_abstract",
                xpath="-2+3",
                anchor_status="abstract_matched",
            ),
            anchor_verified=False,
            data_origin="literature_extracted",
        ),
        EvidenceUnit(
            evidence_id="ev-inj-002",
            source_id="src-inj-001",
            evidence_tier=EvidenceTier.L2_ABSTRACT_ONLY,
            kind="limitation",
            verbatim_quote="@SUM(A1:A2)",
            anchor=SourceSpan(
                parser_engine="api_abstract",
                xpath='\t=WEBSERVICE("http://evil")',
                anchor_status="abstract_matched",
            ),
            anchor_verified=False,
            data_origin="literature_extracted",
        ),
        EvidenceUnit(
            evidence_id="ev-inj-003",
            source_id="src-inj-001",
            evidence_tier=EvidenceTier.L2_ABSTRACT_ONLY,
            kind="method_detail",
            verbatim_quote="\r=1+2",
            anchor=SourceSpan(
                parser_engine="api_abstract",
                anchor_status="abstract_matched",
            ),
            anchor_verified=False,
            data_origin="literature_extracted",
        ),
    ]

    out_xlsx = tmp_path / "safe_matrix.xlsx"
    info = export_matrix_xlsx(
        out_xlsx,
        catalog=SourceCatalog(sources=[malicious_source]),
        evidence=ev_units,
        workspace_id="=SUM(1,2)",
    )
    assert Path(info["output_path"]).is_file()

    wb = load_workbook(out_xlsx, data_only=False)
    try:
        for sheet_name in wb.sheetnames:
            ws = wb[sheet_name]
            for row in ws.iter_rows():
                for cell in row:
                    assert cell.data_type != "f", (
                        f"Formula cell leaked in {sheet_name}!{cell.coordinate}: {cell.value!r}"
                    )
        mat = wb["Literature Matrix"]
        # Title is col 5, Authors col 3, Venue col 6, Evidence Units count (numeric) col 11
        assert str(mat.cell(row=2, column=5).value).startswith("'=HYPERLINK")
        assert str(mat.cell(row=2, column=3).value).startswith("'+CMD")
        assert str(mat.cell(row=2, column=6).value).startswith("'  =1+1")
        assert mat.cell(row=2, column=11).value == 3  # numeric preserved!
        assert mat.cell(row=2, column=11).data_type == "n"
    finally:
        wb.close()

    # NTFS ADS and reserved device names rejected fail-closed
    with pytest.raises(PathEscapeError):
        export_matrix_xlsx(
            tmp_path / "matrix.xlsx:hidden",
            catalog=SourceCatalog(sources=[]),
            evidence=[],
        )
    with pytest.raises(PathEscapeError):
        export_matrix_xlsx(
            tmp_path / "CON.xlsx",
            catalog=SourceCatalog(sources=[]),
            evidence=[],
        )


# ---------------------------------------------------------------------------
# 2. V21-018: md_to_docx Confinement/Fences, docx_writer Hardening & T07 E2E
# ---------------------------------------------------------------------------


def test_v21_018_md_to_docx_image_confinement_code_fences_and_docx_writer_guards(
    tmp_path: Path,
) -> None:
    ws = Workspace.init_workspace(tmp_path / "ws-docx", locale="tr", title="DOCX Güvenlik Testi")
    outside_png = tmp_path / "secret.png"
    outside_png.write_bytes(TINY_PNG_BYTES)

    # 1. Path traversal escaping workspace root, UNC, absolute, ADS, and bad width fail closed
    for bad_img_md in (
        "![Escape](../../secret.png)",
        r"![UNC](\\evil-host\share\leak.png)",
        f"![Abs]({outside_png.as_posix()})",
        "![ADS](fig.png:hidden)",
    ):
        md = ws.outputs_dir / "bad_img.md"
        write_text_utf8(md, f"# Başlık\n\n{bad_img_md}\n")
        with pytest.raises(PathEscapeError):
            build_docx(md, ws.outputs_dir / "out.docx", workspace=ws)

    # Standalone mode also blocks '../secret.png' escaping md parent directory
    standalone_dir = tmp_path / "standalone_sub"
    standalone_dir.mkdir()
    standalone_md = standalone_dir / "doc.md"
    write_text_utf8(standalone_md, "# Standalone\n\n![Escape](../secret.png)\n")
    with pytest.raises(PathEscapeError):
        build_docx(standalone_md, standalone_dir / "out.docx")

    # Invalid figure width fails closed
    valid_png = ws.outputs_dir / "fig_ok.png"
    valid_png.write_bytes(TINY_PNG_BYTES)
    md_bad_w = ws.outputs_dir / "bad_width.md"
    write_text_utf8(md_bad_w, "# Başlık\n\n![Geniş](fig_ok.png){width=99.5}\n")
    with pytest.raises(ValueError, match="width"):
        build_docx(md_bad_w, ws.outputs_dir / "out_w.docx", workspace=ws)

    # 2. CommonMark fenced code blocks MUST NOT turn '#' into Heading 1 or '|' into tables (AUD-047)
    md_code = ws.outputs_dir / "fenced.md"
    write_text_utf8(
        md_code,
        "# Real Heading\n\n"
        "```python\n"
        "# Code comment not heading\n"
        "| col1 | col2 |\n"
        "| --- | --- |\n"
        "| 1 | 2 |\n"
        "```\n",
    )
    out_code = ws.outputs_dir / "fenced.docx"
    info = build_docx(md_code, out_code, workspace=ws)
    assert info["tables_count"] == 0
    doc = Document(str(out_code))
    headings = [
        (p.style.name, p.text) for p in doc.paragraphs if p.style.name.startswith("Heading")
    ]
    assert headings == [("Heading 1", "Real Heading")]
    assert len(doc.tables) == 0
    assert any("# Code comment not heading" in p.text for p in doc.paragraphs)

    # 3. SectionWriter.before_signature when signature table is the very first body child (AUD-048)
    doc_sig = Document()
    ensure_styles(doc_sig)
    # Remove default empty paragraph so signature table is body's first child
    for p in list(doc_sig.paragraphs):
        p._p.getparent().remove(p._p)
    tbl = doc_sig.add_table(rows=1, cols=1)
    tbl.rows[0].cells[0].text = "İMZA"
    writer = SectionWriter.before_signature(doc_sig)
    writer.text("Inserted before first-child signature table.")
    assert doc_sig.paragraphs[0].text == "Inserted before first-child signature table."

    # 4. col_widths_cm length mismatch and non-positive values raise ValueError (AUD-048)
    with pytest.raises(ValueError, match="col_widths_cm length"):
        writer.table([["A", "B", "C"], ["1", "2", "3"]], "Bad Widths", col_widths_cm=[2.0])
    with pytest.raises(ValueError, match="finite positive"):
        writer.table([["A", "B"], ["1", "2"]], "Neg Widths", col_widths_cm=[-1.0, 5.0])

    # 5. add_seq_field() rejects disallowed SEQ field kind (AUD-053)
    with pytest.raises(ValueError, match="Disallowed SEQ field kind"):
        add_seq_field(doc_sig.paragraphs[0], 'Tablo \\* ARABIC } { INCLUDETEXT "x"', 1)

    # 6. open_template() runs validate_ooxml_zip() rejecting DTD/XXE archives (V21-017)
    xxe_tpl = tmp_path / "xxe_tpl.docx"
    with zipfile.ZipFile(xxe_tpl, "w") as zf:
        zf.writestr(
            "word/document.xml",
            '<?xml version="1.0"?><!DOCTYPE a [<!ENTITY x SYSTEM "file:///etc/hosts">]><a/>',
        )
    with pytest.raises(ValueError, match="DTD|ENTITY"):
        open_template(xxe_tpl)


def test_v21_018_t07_template_preserving_export_and_docx_audit_chain(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ws = Workspace.init_workspace(
        tmp_path / "t07-chain-ws",
        pack_id=TUBITAK_2209A_PACK_ID,
        locale="tr",
        title="T07 Şablon Doğrulama Projesi",
    )
    ws.save_catalog(_make_sample_catalog())
    fig_path = ws.outputs_dir / "sonuc_grafik.png"
    fig_path.write_bytes(TINY_PNG_BYTES)

    t07_md = ws.outputs_dir / "t07-report.md"
    write_text_utf8(
        t07_md,
        """---
title: Kanıt Tabanlı Akademik Değerlendirme Raporu
lead: Ayşe Yılmaz
advisor: Prof. Dr. Zeynep Demir
subject: Akademik kaynak doğrulama
dates: 01.01.2026 - 31.12.2026
date: 31.12.2026
---

# Proje konusu hakkında kısa bilgi

Bu çalışma Cohen (1960) katsayısını temel alarak akademik doğrulama sürecini incelemektedir.

# Rapor dönemlerinde yapılan çalışmalar

Veri toplama ve analiz sonuçları Tablo 1 ve Şekil 1 içinde sunulmuştur.

Tablo: Özet ölçütler
| Ölçüt | Değer |
| --- | ---: |
| Kappa | 0,84 |
| F1 | 0,91 |

![Ölçüt dağılımı](sonuc_grafik.png){width=10}

# Sonuç

Önerilen yöntem yüksek tutarlılık sağlamıştır (Cohen, 1960).

# Çıktılar

Açık kaynak doğrulama betiği ve teknik rapor üretilmiştir.

# Proje ile ilgili harcama kalemleri

Bütçe kalemleri sarf malzemesi ve hizmet alımı kapsamında planlanmıştır.

## Kaynaklar

[[KAYNAKCA]]
""",
    )

    t07_template = (
        pack_root(TUBITAK_2209A_PACK_ID) / "templates" / "official-report-template.docx"
    )
    out_docx = ws.outputs_dir / "final" / "t07-filled.docx"

    code, env = _run_cli_json(
        capsys,
        [
            "export",
            "docx",
            str(t07_md),
            str(out_docx),
            "--template",
            str(t07_template),
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert code == int(ExitCode.OK), env
    assert env["data"]["template_path"] == str(t07_template.resolve())
    assert env["data"]["tables_count"] == 1
    assert env["data"]["figures_count"] == 1
    assert env["data"]["references_count"] == 1
    assert out_docx.is_file()

    # T07 report validator + docx_audit both pass on the generated DOCX (XMOD-02)
    t07_rep = validate_t07_report(out_docx, workspace=ws)
    assert t07_rep["ok"] is True, t07_rep["errors"]
    assert t07_rep["checks"]["empty_sections"] == []

    audit_rep = check_docx_report(out_docx, workspace=ws)
    assert audit_rep["ok"] is True, audit_rep["problems"]


# ---------------------------------------------------------------------------
# 3. V21-019: docx_to_pdf.ps1 Security & pdf_render.py Word COM / soffice Tests
# ---------------------------------------------------------------------------


def test_v21_019_ps1_security_and_pdf_render_word_com_and_soffice_atomic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Inspect docx_to_pdf.ps1: pure CRLF, no BOM, AutomationSecurity=3, -LiteralPath, safe fields
    ps1 = word_script_path()
    raw = ps1.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")
    assert b"\r\n" in raw
    assert b"\n" not in raw.replace(b"\r\n", b"")
    ps_text = raw.decode("utf-8")
    assert "$word.AutomationSecurity = 3" in ps_text
    assert "Resolve-Path -LiteralPath $Docx" in ps_text
    assert "@(12, 13, 26, 33)" in ps_text
    assert "[void]$doc.Fields.Update()" not in ps_text

    # Paths with spaces, brackets '[v1]', and Turkish characters
    special_dir = tmp_path / "Rapor [v1] Öğrenci"
    special_dir.mkdir(parents=True)
    docx_file = special_dir / "Sonuç Raporu [Final].docx"
    Document().save(str(docx_file))
    target_pdf = special_dir / "Sonuç Raporu [Final].pdf"
    sample_pdf = make_text_pdf(tmp_path / "sample.pdf", [["Sayfa 1 içerik"]])
    valid_pdf_bytes = sample_pdf.read_bytes()

    class _Done:
        def __init__(self, rc: int = 0, stdout: str = "", stderr: str = "") -> None:
            self.returncode = rc
            self.stdout = stdout
            self.stderr = stderr

    # 2. Mocked Word COM success: named -Docx, atomic temp PDF -> target_pdf
    captured_word_cmds: list[list[str]] = []

    def _fake_word_ok(cmd: list[str], **_kwargs: Any) -> _Done:
        captured_word_cmds.append(cmd)
        tmp_out = Path(cmd[cmd.index("-Pdf") + 1])
        tmp_out.write_bytes(valid_pdf_bytes)
        return _Done(0, stdout=f"PDF: {tmp_out}")

    monkeypatch.setattr("research_intel.export.pdf_render.find_powershell", lambda: "powershell")
    monkeypatch.setattr("research_intel.export.pdf_render.subprocess.run", _fake_word_ok)

    w_res = convert_with_word(docx_file, target_pdf)
    assert w_res.engine == "word"
    assert w_res.pdfa_guaranteed is True
    assert w_res.page_count == 1
    assert target_pdf.read_bytes() == valid_pdf_bytes
    assert "-Docx" in captured_word_cmds[0]
    assert captured_word_cmds[0][captured_word_cmds[0].index("-Docx") + 1] == str(docx_file)

    # 3. Failed Word COM conversion MUST preserve existing PDF atomically (AUD-022 / WIN-03)
    original_sentinel = b"%PDF-1.4\n%ORIGINAL-MUST-SURVIVE\n%%EOF\n"
    target_pdf.write_bytes(original_sentinel)

    monkeypatch.setattr(
        "research_intel.export.pdf_render.subprocess.run",
        lambda _cmd, **_kw: _Done(1, stderr="Word COM error"),
    )
    with pytest.raises(RuntimeError, match="Word PDF conversion failed"):
        convert_with_word(docx_file, target_pdf)
    assert target_pdf.read_bytes() == original_sentinel

    # Timeout path in Word COM
    def _raise_timeout(cmd: list[str], **kw: Any) -> Any:
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=kw.get("timeout", 5))

    monkeypatch.setattr("research_intel.export.pdf_render.subprocess.run", _raise_timeout)
    with pytest.raises(RuntimeError, match="timed out"):
        convert_with_word(docx_file, target_pdf, timeout=5)
    assert target_pdf.read_bytes() == original_sentinel

    # 4. Mocked LibreOffice soffice: isolated -env:UserInstallation, '--', atomic replace
    captured_lo_cmds: list[list[str]] = []

    def _fake_soffice_ok(cmd: list[str], **_kw: Any) -> _Done:
        captured_lo_cmds.append(cmd)
        outdir = Path(cmd[cmd.index("--outdir") + 1])
        (outdir / f"{docx_file.stem}.pdf").write_bytes(valid_pdf_bytes)
        return _Done(0)

    monkeypatch.setattr("research_intel.export.pdf_render.subprocess.run", _fake_soffice_ok)
    lo_res = convert_with_soffice(docx_file, target_pdf, "soffice")
    assert lo_res.engine == "libreoffice"
    assert lo_res.pdfa_guaranteed is False
    assert lo_res.page_count == 1
    assert any(arg.startswith("-env:UserInstallation=file:") for arg in captured_lo_cmds[0])
    dash_idx = captured_lo_cmds[0].index("--")
    assert captured_lo_cmds[0][dash_idx + 1] == str(docx_file)

    # Failed soffice preserves existing PDF atomically
    target_pdf.write_bytes(original_sentinel)
    monkeypatch.setattr(
        "research_intel.export.pdf_render.subprocess.run",
        lambda _cmd, **_kw: _Done(1, stderr="soffice crashed"),
    )
    with pytest.raises(RuntimeError, match="LibreOffice PDF conversion failed"):
        convert_with_soffice(docx_file, target_pdf, "soffice")
    assert target_pdf.read_bytes() == original_sentinel

    # soffice timeout path
    monkeypatch.setattr("research_intel.export.pdf_render.subprocess.run", _raise_timeout)
    with pytest.raises(RuntimeError, match="timed out"):
        convert_with_soffice(docx_file, target_pdf, timeout=5, soffice="soffice")

    # 5. render_docx_to_pdf fallback from failed Word -> soffice + missing both engines error
    monkeypatch.setattr("research_intel.export.pdf_render._is_windows", lambda: True)
    monkeypatch.setattr("research_intel.export.pdf_render.find_powershell", lambda: "powershell")
    monkeypatch.setattr("research_intel.export.pdf_render.find_soffice", lambda: "soffice")

    def _word_fail_soffice_ok(cmd: list[str], **_kw: Any) -> _Done:
        if cmd[0] == "powershell":
            return _Done(1, stderr="COM unavailable")
        outdir = Path(cmd[cmd.index("--outdir") + 1])
        (outdir / f"{docx_file.stem}.pdf").write_bytes(valid_pdf_bytes)
        return _Done(0)

    monkeypatch.setattr("research_intel.export.pdf_render.subprocess.run", _word_fail_soffice_ok)
    fb_res = render_docx_to_pdf(docx_file, target_pdf)
    assert fb_res.engine == "libreoffice"
    assert any("Word COM unavailable" in w for w in fb_res.warnings)

    monkeypatch.setattr("research_intel.export.pdf_render.find_powershell", lambda: None)
    monkeypatch.setattr("research_intel.export.pdf_render.find_soffice", lambda: None)
    with pytest.raises(RuntimeError, match="PDF rendering engine"):
        render_docx_to_pdf(docx_file, target_pdf)

    # 6. Additional pdf_render branches: find_powershell/find_soffice/read_pdf_page_count/errors
    with pytest.raises(RuntimeError, match="PowerShell executable not found"):
        convert_with_word(docx_file, target_pdf)

    monkeypatch.setattr("research_intel.export.pdf_render.find_powershell", lambda: "powershell")
    monkeypatch.setattr(
        "research_intel.export.pdf_render.word_script_path",
        lambda: tmp_path / "missing_script.ps1",
    )
    with pytest.raises(FileNotFoundError, match="Word COM script not found"):
        convert_with_word(docx_file, target_pdf)
    monkeypatch.setattr("research_intel.export.pdf_render.word_script_path", word_script_path)

    # Word fails AND soffice missing -> propagates word_error + SETUP_HINT
    monkeypatch.setattr(
        "research_intel.export.pdf_render.subprocess.run",
        lambda _cmd, **_kw: _Done(1, stderr="COM broken"),
    )
    with pytest.raises(RuntimeError, match="COM broken"):
        render_docx_to_pdf(docx_file, target_pdf)

    # Direct Word success path via render_docx_to_pdf
    monkeypatch.setattr("research_intel.export.pdf_render.subprocess.run", _fake_word_ok)
    direct_w = render_docx_to_pdf(docx_file, target_pdf)
    assert direct_w.engine == "word" and direct_w.pdfa_guaranteed is True

    # Missing input DOCX raises FileNotFoundError
    with pytest.raises(FileNotFoundError, match="DOCX file not found"):
        render_docx_to_pdf(tmp_path / "nonexistent.docx", target_pdf)

    # read_pdf_page_count returns None on corrupt bytes
    corrupt_pdf = tmp_path / "corrupt.pdf"
    corrupt_pdf.write_bytes(b"not-a-pdf")
    assert read_pdf_page_count(corrupt_pdf) is None

    # find_powershell & find_soffice candidate discovery paths
    monkeypatch.setattr(
        "research_intel.export.pdf_render.shutil.which",
        lambda name: "/usr/bin/pwsh" if name == "pwsh" else None,
    )
    assert find_powershell() == "/usr/bin/pwsh"
    fake_so = tmp_path / "soffice.exe"
    fake_so.write_text("", encoding="utf-8")
    monkeypatch.setattr("research_intel.export.pdf_render.sys.platform", "win32")
    monkeypatch.setattr(
        "research_intel.export.pdf_render._SOFFICE_CANDIDATES",
        {"win32": (str(fake_so),)},
    )
    assert find_soffice() == str(fake_so)
    monkeypatch.setattr("research_intel.export.pdf_render._SOFFICE_CANDIDATES", {"win32": ()})
    assert find_soffice() is None


# ---------------------------------------------------------------------------
# 4. V21-023: Turkish İ Aliases, Verbatim BibTeX, format_citations,
#    --include-blocked x3 & EXPORT_EXTENSION_MODULES Wave B Hook
# ---------------------------------------------------------------------------


def test_v21_023_turkish_i_alias_bibtex_escape_citations_and_extension_hook(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    catalog = _make_sample_catalog()

    # 1. AUD-019: Turkish İ institution alias MUST NOT fold İ -> I -> ı
    aliases = {"İTÜ": ["İstanbul Teknik Üniversitesi", "İTÜ"]}
    chk = check_citations(
        "İstanbul Teknik Üniversitesi (2024) tarafından yayınlanan rapor incelendi.",
        catalog,
        institution_aliases=aliases,
    )
    assert chk["ok"] is True, chk
    assert "src-itu-2024" in chk["matched_sources"]

    # 2. AUD-049 & BUG-14: verbatim URL/DOI preserves & and %20; _bib_escape balances braces
    escaped = _bib_escape(r"Title } { \textbf{x} & 50% #1 $a_b^c ~d")
    depth = 0
    for ch in escaped:
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
        assert depth >= 0, f"Unbalanced negative brace depth in: {escaped}"
    assert depth == 0

    cohen_rec = catalog.get_by_id("src-cohen-1960")
    assert cohen_rec is not None
    bib_entry = to_bibtex_entry(cohen_rec)
    assert "url = {https://example.org/paper?a=1&b=2%203}" in bib_entry
    assert r"\&" not in bib_entry.split("url = ")[1].splitlines()[0]
    assert "doi = {10.1177/001316446002000104}" in bib_entry

    # Round-trip with malicious braces in title still parses cleanly via _parse_bibtex
    tricky = cohen_rec.model_copy(deep=True)
    tricky.csl.title = r"Unbalanced } { \textbf{Test}"
    tricky_bib = export_bibtex(SourceCatalog(sources=[tricky]))
    parsed = _parse_bibtex(tricky_bib)
    assert len(parsed) == 1
    assert parsed[0]["citekey"] == "Cohen1960"
    assert parsed[0]["year"] == 1960
    assert parsed[0]["url"] == "https://example.org/paper?a=1&b=2%203"

    # 3. XMOD-01 & XMOD-06: format_citations + CLI ri export citations & --include-blocked x3
    ws = Workspace.init_workspace(tmp_path / "cite-ws", locale="tr", title="Atıf Export Testi")
    ws.save_catalog(catalog)

    tub_entries = format_citations(catalog, style="tubitak", include_blocked=False)
    apa_entries = format_citations(catalog, style="apa", locale="tr", include_blocked=False)
    assert len(tub_entries) == 2
    assert len(apa_entries) == 2
    assert all("Retracted Experimental Report" not in e for e in tub_entries)

    cites_file = ws.outputs_dir / "cites.txt"
    code_c, env_c = _run_cli_json(
        capsys,
        [
            "export",
            "citations",
            "--style",
            "apa",
            "--out",
            str(cites_file),
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert code_c == int(ExitCode.OK), env_c
    assert env_c["data"]["count"] == 2
    assert cites_file.is_file()
    assert env_c["provenance_event_id"] is not None

    # --include-blocked across bib, csl, and citations includes retracted & emits warning
    for subcmd in ("bib", "csl", "citations"):
        code_b, env_b = _run_cli_json(
            capsys,
            ["export", subcmd, "--include-blocked", "--workspace", str(ws.root), "--json"],
        )
        assert code_b == int(ExitCode.OK), env_b
        assert any(w["code"] == "BLOCKED_SOURCES_INCLUDED" for w in env_b["warnings"])
        count_val = env_b["data"].get("entries_count", env_b["data"].get("count"))
        assert count_val == 3

    # 4. RT-03 Wave B hook: EXPORT_EXTENSION_MODULES registers fake ext_export_prisma cleanly
    assert "research_intel.cli.ext_export_prisma" in cmd_export.EXPORT_EXTENSION_MODULES
    fake_mod_name = "research_intel.cli.ext_export_prisma"
    fake_mod = types.ModuleType(fake_mod_name)

    def _register_subcommands(
        subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
        global_parent: argparse.ArgumentParser,
    ) -> None:
        p = subparsers.add_parser("prisma-flow", parents=[global_parent], help="Fake PRISMA flow.")
        p.add_argument("--format", choices=["mermaid", "svg"], default="mermaid")
        p.set_defaults(handler=lambda _args: 0)

    fake_mod.register_subcommands = _register_subcommands  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, fake_mod_name, fake_mod)
    clear_parser_cache()
    try:
        parser = build_parser(eager=True)
        parsed_ns = parser.parse_args(["export", "prisma-flow", "--format", "svg"])
        assert parsed_ns.export_action == "prisma-flow"
        assert parsed_ns.format == "svg"
    finally:
        clear_parser_cache()
