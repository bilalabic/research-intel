"""Generalized DOCX, PDF, and Markdown draft importer (zero pack-specific hardcoded hints)."""

from __future__ import annotations

import re
import zipfile
from pathlib import Path
from typing import Any

from docx import Document
from docx.oxml.ns import qn
from lxml import etree
from pydantic import BaseModel, ConfigDict, Field

from research_intel.core.io_utils import read_text_utf8, sha256_file, write_text_utf8
from research_intel.core.security import validate_ooxml_zip
from research_intel.core.text import _is_fence_close, _match_fence_open, fold_tr, parse_pipe_tables
from research_intel.ingest.pdf_light import parse_pdf

_NUMBERED_HEADING_RE = re.compile(r"^\s*(\d+(?:\.\d+)*\.?)\s+\S")
_MD_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
_UNIT_OR_COUNT_PREFIXES: frozenset[str] = frozenset(
    {
        "mg",
        "ml",
        "cm",
        "mm",
        "kg",
        "hz",
        "khz",
        "mhz",
        "gb",
        "mb",
        "ms",
        "sec",
        "min",
        "%",
        "percent",
        "patients",
        "participants",
        "subjects",
        "samples",
        "studies",
        "trials",
        "days",
        "weeks",
        "months",
        "years",
        "hours",
        "katılımcı",
        "hasta",
        "örnek",
        "çalışma",
    }
)
_REFERENCE_HEADINGS: frozenset[str] = frozenset(
    {"references", "bibliography", "kaynakça", "kaynaklar"}
)
_APPENDIX_HEADINGS: frozenset[str] = frozenset({"appendix", "appendices", "ek", "ekler"})
_COMMON_UNNUMBERED_HEADINGS: frozenset[str] = frozenset(
    {
        "abstract",
        "summary",
        "introduction",
        "methods",
        "methodology",
        "results",
        "discussion",
        "conclusion",
        "conclusions",
        "references",
        "bibliography",
        "appendix",
        "özet",
        "giriş",
        "yöntem",
        "bulgular",
        "tartışma",
        "sonuç",
        "kaynakça",
        "kaynaklar",
        "ekler",
    }
)


class DraftHeading(BaseModel):
    """Heading discovered in an imported draft document."""

    model_config = ConfigDict(extra="forbid")

    level: int = Field(..., ge=1, le=6)
    title: str
    line: int = Field(..., ge=1)
    chars: int = Field(default=0, ge=0)
    words: int = Field(default=0, ge=0)


class DraftImportResult(BaseModel):
    """Structured result of importing a DOCX, PDF, or Markdown draft."""

    model_config = ConfigDict(extra="forbid")

    source_path: str
    output_path: str | None = None
    source_sha256: str
    source_format: str
    markdown: str
    headings: list[DraftHeading] = Field(default_factory=list)
    word_count: int = Field(default=0, ge=0)
    char_count: int = Field(default=0, ge=0)
    table_count: int = Field(default=0, ge=0)
    warnings: list[str] = Field(default_factory=list)


def _format_md_table(rows: list[list[str]]) -> list[str]:
    if not rows:
        return []
    width = max(len(r) for r in rows)
    if width == 0:
        return []
    padded = [r + [""] * (width - len(r)) for r in rows]
    escaped = [[c.replace("\n", " ").replace("|", r"\|").strip() for c in r] for r in padded]
    lines = [
        "| " + " | ".join(escaped[0]) + " |",
        "|" + " --- |" * width,
    ]
    for row in escaped[1:]:
        lines.append("| " + " | ".join(row) + " |")
    return lines


def _extract_docx_table_rows(tbl: Any) -> list[list[str]]:
    """Extract DOCX table rows deduplicating horizontally and vertically merged cells."""
    raw_rows: list[list[str]] = []
    # Store lxml _Element proxies directly (not id(tc)) so CPython cannot free
    # ephemeral proxies between rows and reuse their memory addresses for later cells.
    seen_tcs: set[Any] = set()
    for row in tbl.rows:
        row_cells: list[str] = []
        seen_in_row: set[Any] = set()
        for cell in row.cells:
            tc = cell._tc
            if tc in seen_in_row or tc in seen_tcs:
                # Horizontal gridSpan or vertical vMerge continuation -> empty cell
                row_cells.append("")
                continue
            # Also detect explicit OOXML <w:vMerge/> continuation without val="restart"
            tc_pr = tc.find(qn("w:tcPr"))
            v_merge = tc_pr.find(qn("w:vMerge")) if tc_pr is not None else None
            if v_merge is not None and (v_merge.get(qn("w:val")) or "").lower() != "restart":
                seen_in_row.add(tc)
                row_cells.append("")
                continue
            seen_in_row.add(tc)
            seen_tcs.add(tc)
            row_cells.append(cell.text.strip().replace("\n", " "))
        raw_rows.append(row_cells)
    return raw_rows


def _extract_docx_footnotes(path: Path) -> list[str]:
    """Extract real footnotes from ``word/footnotes.xml`` inside a validated OOXML DOCX."""
    footnotes: list[str] = []
    try:
        with zipfile.ZipFile(path, "r") as zf:
            if "word/footnotes.xml" not in zf.namelist():
                return []
            xml_bytes = zf.read("word/footnotes.xml")
    except (OSError, zipfile.BadZipFile):
        return []

    parser = etree.XMLParser(
        resolve_entities=False,
        no_network=True,
        load_dtd=False,
        dtd_validation=False,
        huge_tree=False,
    )
    try:
        root = etree.fromstring(xml_bytes, parser=parser)
    except etree.XMLSyntaxError:
        return []

    for fn in root:
        tag_local = fn.tag.rsplit("}", 1)[-1] if isinstance(fn.tag, str) else ""
        if tag_local != "footnote":
            continue
        fn_type = (fn.get(qn("w:type")) or fn.get("type") or "").strip().lower()
        if fn_type in {"separator", "continuationseparator", "continuationnotice"}:
            continue
        fn_id = (fn.get(qn("w:id")) or fn.get("id") or "").strip()
        text = re.sub(r"\s+", " ", "".join(t.text or "" for t in fn.iter(qn("w:t")))).strip()
        if fn_id and text:
            footnotes.append(f"[^{fn_id}]: {text}")
    return footnotes


def _docx_to_markdown(path: Path) -> str:
    validate_ooxml_zip(path)
    doc = Document(str(path))
    out: list[str] = []
    body = doc.element.body
    tables = {t._tbl: t for t in doc.tables}
    paragraphs = {p._p: p for p in doc.paragraphs}

    for child in body.iterchildren():
        if child.tag == qn("w:p") and child in paragraphs:
            para = paragraphs[child]
            text = para.text.strip()
            if not text:
                continue
            style_name = (para.style.name or "").strip().lower() if para.style is not None else ""
            level: int | None = None
            m = re.search(r"(?:heading|başlık|baslik)\s*(\d)", style_name)
            if m:
                level = int(m.group(1))
            elif style_name in {"title", "konu başlığı"}:
                level = 1
            if level is not None:
                out.append(f"{'#' * min(max(level, 1), 6)} {text}")
            elif "list" in style_name or "liste" in style_name:
                out.append(f"- {text}")
            else:
                out.append(text)
            out.append("")
        elif child.tag == qn("w:tbl") and child in tables:
            raw_rows = _extract_docx_table_rows(tables[child])
            tbl_lines = _format_md_table(raw_rows)
            if tbl_lines:
                out.extend(tbl_lines)
                out.append("")

    footnotes = _extract_docx_footnotes(path)
    if footnotes:
        out.extend(footnotes)
        out.append("")

    return _normalize_blank_lines("\n".join(out))


def _is_pdf_heading_line(line: str) -> bool:
    if len(line) > 85 or line.endswith((".", ",", ";", ":")):
        return False
    m = _NUMBERED_HEADING_RE.match(line)
    if not m:
        return False
    raw_prefix = m.group(1)
    first = int(raw_prefix.split(".")[0])
    rest = line[m.end(1) :].strip()
    words = rest.split()
    if not (
        first <= 25
        and 1 <= len(words) <= 10
        and rest[:1].isupper()
        and "http" not in rest.lower()
    ):
        return False
    # Reject dotless measurement/count phrases like "12 Patients" or "5 Studies"
    if "." not in raw_prefix and fold_tr(words[0], ascii_fold=False) in _UNIT_OR_COUNT_PREFIXES:
        return False
    return True


def _heading_tail_folded(line: str) -> str:
    stripped = re.sub(r"^\s*\d+(?:\.\d+)*\.?\s*", "", line).strip()
    return fold_tr(stripped, ascii_fold=False)


def _pdf_to_markdown(path: Path) -> tuple[str, list[str]]:
    doc = parse_pdf(path, extract_tables=True)
    warnings = list(doc.warnings)
    if not doc.full_text.strip():
        raise ValueError(
            f"{path.name}: no extractable text found in PDF (it may be scanned); "
            "provide DOCX/Markdown or OCR-processed PDF."
        )

    out: list[str] = []
    in_references = False
    for page in doc.pages:
        for raw_line in page.text.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            folded_full = fold_tr(line, ascii_fold=False)
            folded_tail = _heading_tail_folded(line)

            if folded_full in _APPENDIX_HEADINGS or folded_tail.startswith(("appendix", "ekler")):
                in_references = False

            if not in_references and _is_pdf_heading_line(line):
                prefix = line.split()[0].strip(".")
                depth = prefix.count(".") + 1
                out.extend(["", f"{'#' * min(depth + 1, 6)} {line}", ""])
                if folded_tail in _REFERENCE_HEADINGS:
                    in_references = True
            elif folded_full in _COMMON_UNNUMBERED_HEADINGS:
                out.extend(["", f"## {line}", ""])
                if folded_full in _REFERENCE_HEADINGS:
                    in_references = True
                elif folded_full in _APPENDIX_HEADINGS:
                    in_references = False
            else:
                out.append(line)
        for tbl in page.tables:
            rows = ([tbl.headers] if tbl.headers else []) + list(tbl.rows)
            tbl_lines = _format_md_table(rows)
            if tbl_lines:
                out.extend(["", *tbl_lines, ""])

    return _normalize_blank_lines("\n".join(out)), warnings


def _normalize_blank_lines(text: str) -> str:
    cleaned = text.replace("\r\n", "\n").replace("\r", "\n")
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned + ("\n" if cleaned else "")


def extract_markdown_headings(md: str) -> list[DraftHeading]:
    """Extract ordered ATX headings with section character/word counts (CommonMark fences)."""
    lines = md.splitlines()
    raw_headings: list[tuple[int, int, str]] = []
    in_fence = False
    fence_char = ""
    fence_len = 0

    for idx, line in enumerate(lines):
        if not in_fence:
            opened = _match_fence_open(line)
            if opened is not None:
                in_fence = True
                fence_char, fence_len = opened
                continue
        else:
            if _is_fence_close(line, fence_char, fence_len):
                in_fence = False
                fence_char = ""
                fence_len = 0
            continue
        m = _MD_HEADING_RE.match(line)
        if m:
            raw_headings.append((idx, len(m.group(1)), m.group(2).strip()))

    result: list[DraftHeading] = []
    for pos, (line_idx, level, title) in enumerate(raw_headings):
        end_idx = len(lines)
        for next_line_idx, next_level, _ in raw_headings[pos + 1 :]:
            if next_level <= level:
                end_idx = next_line_idx
                break
        body = "\n".join(lines[line_idx + 1 : end_idx]).strip()
        result.append(
            DraftHeading(
                level=level,
                title=title,
                line=line_idx + 1,
                chars=len(body),
                words=len(body.split()),
            )
        )
    return result


def convert_draft_to_markdown(path: Path | str) -> tuple[str, str, list[str]]:
    """Convert DOCX, PDF, Markdown, or TXT into normalized UTF-8 LF Markdown."""
    target = Path(path)
    if not target.is_file():
        raise FileNotFoundError(f"Draft file not found: {target}")

    suffix = target.suffix.lower()
    if suffix == ".docx":
        return _docx_to_markdown(target), "docx", []
    if suffix == ".pdf":
        md, warnings = _pdf_to_markdown(target)
        return md, "pdf", warnings
    if suffix in {".md", ".markdown", ".txt"}:
        md = _normalize_blank_lines(read_text_utf8(target))
        return md, "markdown" if suffix != ".txt" else "text", []
    raise ValueError(f"Unsupported draft format {suffix!r}; expected .docx, .pdf, .md, or .txt.")


def import_draft(
    source_path: Path | str,
    *,
    out_path: Path | str | None = None,
    force: bool = False,
) -> DraftImportResult:
    """Import an existing draft (DOCX, PDF, Markdown, TXT) into clean structured Markdown."""
    src = Path(source_path).resolve()
    if out_path is not None:
        out = Path(out_path).resolve()
        if out.exists() and not force:
            raise FileExistsError(
                f"Output file already exists: {out}; pass force=True to overwrite."
            )
    else:
        out = None

    md, fmt, warnings = convert_draft_to_markdown(src)
    digest = sha256_file(src)
    headings = extract_markdown_headings(md)
    tables = parse_pipe_tables(md)

    if out is not None:
        write_text_utf8(out, md)

    return DraftImportResult(
        source_path=str(src),
        output_path=str(out) if out is not None else None,
        source_sha256=digest,
        source_format=fmt,
        markdown=md,
        headings=headings,
        word_count=len(md.split()),
        char_count=len(md),
        table_count=len(tables),
        warnings=warnings,
    )


def summarize_draft(result: DraftImportResult) -> dict[str, Any]:
    """Return compact CLI-friendly summary dictionary (omitting full body text)."""
    return result.model_dump(mode="json", exclude={"markdown"})
