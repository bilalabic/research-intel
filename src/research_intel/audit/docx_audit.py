"""General-purpose DOCX quality audit (empty sections, placeholders, SEQ fields, captions).

Contains zero hardcoded legacy style names (e.g., no ``KL Body``/``KL Caption``/``KL Reference``).
"""

from __future__ import annotations

import re
import unicodedata
from pathlib import Path
from typing import TYPE_CHECKING, Any

from docx import Document
from docx.oxml.ns import qn

from research_intel.audit.privacy import _extract_docx_lines
from research_intel.core.security import validate_ooxml_zip
from research_intel.core.text import extract_citations, fold_tr
from research_intel.core.workspace import Workspace
from research_intel.schemas.catalog import SourceCatalog
from research_intel.schemas.common import VERIFIED_EVIDENCE_TIERS, EvidenceTier

if TYPE_CHECKING:
    from docx.document import Document as DocxDocument

_DOCX_PLACEHOLDER_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("TBD", re.compile(r"\bTBD\b")),
    ("TODO", re.compile(r"\bTODO\b")),
    ("XXX", re.compile(r"\bXXX\b")),
    ("[KAYNAK", re.compile(r"\[KAYNAK", re.IGNORECASE)),
    ("[CITATION", re.compile(r"\[CITATION", re.IGNORECASE)),
    ("[DOĞRULANMADI", re.compile(r"\[DO[ĞG]RULANMADI", re.IGNORECASE)),
    ("[UNVERIFIED", re.compile(r"\[UNVERIFIED", re.IGNORECASE)),
    ("[ATIF", re.compile(r"\[ATIF", re.IGNORECASE)),
    ("???", re.compile(r"\?\?\?")),
    ("Lorem ipsum", re.compile(r"\bLorem\s+ipsum\b", re.IGNORECASE)),
    ("koyu harflerle yazılacak", re.compile(r"koyu\s+harflerle\s+yaz[ıi]lacak", re.IGNORECASE)),
)

_SYNTHETIC_MARKERS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("SENTETİK", re.compile(r"(?:\bSENTET[İI]K(?:[_-]\w+)?\b|\[SENTET[İI]K(?:\s+\w+)?\])")),
    ("synthetic_demo", re.compile(r"\bsynthetic_demo\b", re.IGNORECASE)),
    ("mock-data.json", re.compile(r"\bmock[-_]data\.json\b", re.IGNORECASE)),
    (
        "SYNTHETIC_DATA",
        re.compile(
            r"(?:\[SYNTHETIC(?:\s+DATA)?\]|\bSYNTHETIC_DATA\b|\bMOCK_DATA\b)",
            re.IGNORECASE,
        ),
    ),
)

_CAPTION_PREFIX_RE = re.compile(
    r"^\s*(Şekil|Tablo|Figure|Table)\s+(\d+)\s*[.:–—-]",
    re.IGNORECASE,
)
_SEQ_INSTR_RE = re.compile(r'\bSEQ\s+(?:"([^"]+)"|([A-Za-zÇĞİÖŞÜçğıöşü0-9_-]+))', re.IGNORECASE)
_HEADING_STYLE_RE = re.compile(r"^(?:heading|ba[şs]l[ıi]k)\s*(\d+)$", re.IGNORECASE)
_REF_HEADINGS: frozenset[str] = frozenset(
    {"kaynaklar", "kaynakca", "references", "bibliography"}
)

_CANONICAL_CAPTION_KIND: dict[str, str] = {
    "sekil": "Şekil",
    "tablo": "Tablo",
    "figure": "Figure",
    "table": "Table",
}

_SURNAME_RE = r"[A-ZÇĞİÖŞÜ][a-zçğıöşüA-ZÇĞİÖŞÜ'’\-]+"
_YEAR_RE = r"(?:1[89]|20)\d{2}[a-z]?|t\.y\.|n\.d\."


def _canonical_kind(raw: str) -> str | None:
    return _CANONICAL_CAPTION_KIND.get(fold_tr(raw.strip(), ascii_fold=True))


def _paragraph_text(p_el: Any) -> str:
    return "".join(t.text or "" for t in p_el.iter(qn("w:t")))


def _paragraph_style_name(p_el: Any, style_names: dict[str, str]) -> str:
    style_el = p_el.find(f"{qn('w:pPr')}/{qn('w:pStyle')}")
    if style_el is None:
        return ""
    style_id = style_el.get(qn("w:val")) or ""
    return style_names.get(style_id, style_id)


def _heading_level(p_el: Any, style_name: str) -> int | None:
    match = _HEADING_STYLE_RE.match(style_name.strip())
    if match:
        return int(match.group(1))
    outline = p_el.find(f"{qn('w:pPr')}/{qn('w:outlineLvl')}")
    if outline is not None:
        val = outline.get(qn("w:val"))
        if val is not None and val.isdigit():
            lvl = int(val) + 1
            if 1 <= lvl <= 6:
                return lvl
    return None


def _extract_seq_identifiers(p_el: Any) -> list[str]:
    identifiers: list[str] = []
    for instr_el in p_el.iter(qn("w:instrText")):
        text = instr_el.text or ""
        for m in _SEQ_INSTR_RE.finditer(text):
            ident = (m.group(1) or m.group(2) or "").strip()
            if ident:
                identifiers.append(ident)
    for fld_el in p_el.iter(qn("w:fldSimple")):
        instr = fld_el.get(qn("w:instr")) or ""
        for m in _SEQ_INSTR_RE.finditer(instr):
            ident = (m.group(1) or m.group(2) or "").strip()
            if ident:
                identifiers.append(ident)
    return identifiers


def _resolve_ref_author_key(
    entry: str,
    institution_aliases: dict[str, list[str]] | None = None,
) -> str | None:
    if institution_aliases:
        entry_folded = fold_tr(entry.lstrip(), ascii_fold=True)
        candidates: list[tuple[str, str]] = []
        for canonical, aliases in institution_aliases.items():
            c_ascii = fold_tr(canonical, ascii_fold=True)
            candidates.append((c_ascii, c_ascii))
            for alias in aliases:
                candidates.append((fold_tr(alias, ascii_fold=True), c_ascii))
        for form, canon in sorted(candidates, key=lambda item: len(item[0]), reverse=True):
            if form and entry_folded.startswith(form):
                nxt = entry_folded[len(form) : len(form) + 1]
                if not nxt or not nxt.isalnum():
                    return canon
    m_author = re.match(rf"\s*({_SURNAME_RE})", entry)
    if m_author:
        return fold_tr(m_author.group(1), ascii_fold=True)
    return None


def _parse_reference_entry(
    entry: str,
    institution_aliases: dict[str, list[str]] | None = None,
) -> tuple[str, str] | None:
    author = _resolve_ref_author_key(entry, institution_aliases=institution_aliases)
    m_year = re.search(rf"\(({_YEAR_RE})\)", entry) or re.search(rf"\s({_YEAR_RE})\.\s", entry)
    if author and m_year:
        year = m_year.group(1)
        year_norm = year[:4] if year and year[0].isdigit() else year
        return (author, year_norm)
    return None


def _audit_body_blocks(
    doc: DocxDocument,
    style_names: dict[str, str],
) -> tuple[list[dict[str, Any]], list[tuple[str, str, int | None, list[str]]]]:
    """Walk direct body elements (paragraphs and tables) to check empty sections & metadata."""
    empty_section_problems: list[dict[str, Any]] = []
    block_items: list[tuple[str, int | None, str]] = []

    for child in doc.element.body:
        tag = child.tag
        if tag == qn("w:p"):
            text = _paragraph_text(child).strip()
            sname = _paragraph_style_name(child, style_names)
            hlvl = _heading_level(child, sname)
            if hlvl is not None and text:
                block_items.append(("heading", hlvl, text))
            elif text:
                block_items.append(("content", None, text))
        elif tag == qn("w:tbl"):
            block_items.append(("table", None, "<table>"))

    for idx, (kind, level, title) in enumerate(block_items):
        if kind != "heading" or level is None:
            continue
        # Look ahead for next non-empty item
        if idx + 1 >= len(block_items):
            empty_section_problems.append(
                {
                    "code": "EMPTY_SECTION",
                    "section": title,
                    "message": f"Section '{title}' has no content before end of document.",
                }
            )
            continue
        nxt_kind, nxt_level, _ = block_items[idx + 1]
        if nxt_kind == "heading" and nxt_level is not None and nxt_level <= level:
            empty_section_problems.append(
                {
                    "code": "EMPTY_SECTION",
                    "section": title,
                    "message": f"Section '{title}' is empty (no prose or table content).",
                }
            )

    all_paragraphs: list[tuple[str, str, int | None, list[str]]] = []
    for p_el in doc.element.body.iter(qn("w:p")):
        text = _paragraph_text(p_el)
        sname = _paragraph_style_name(p_el, style_names)
        hlvl = _heading_level(p_el, sname)
        seq_ids = _extract_seq_identifiers(p_el)
        all_paragraphs.append((text, sname, hlvl, seq_ids))

    return empty_section_problems, all_paragraphs


def check_docx_report(
    path: Path | str,
    *,
    draft: bool = False,
    workspace: Workspace | None = None,
) -> dict[str, Any]:
    """Audit a DOCX report for structure, captions, SEQ fields, citations, and placeholders."""
    target = Path(path)
    if not target.is_file():
        raise FileNotFoundError(f"DOCX file not found: {target}")

    validate_ooxml_zip(target)
    doc = Document(str(target))
    style_names = {s.style_id: s.name for s in doc.styles if s.style_id and s.name}

    problems: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []

    empty_probs, all_paragraphs = _audit_body_blocks(doc, style_names)
    problems.extend(empty_probs)

    captions: dict[str, list[int]] = {"Şekil": [], "Tablo": [], "Figure": [], "Table": []}
    seq_by_identifier: dict[str, int] = {}
    captions_with_seq = 0
    captions_without_seq = 0

    body_lines: list[str] = []
    ref_entries: list[str] = []
    has_references_section = False
    in_refs = False
    ref_heading_level = 0

    for text, style_name, hlvl, seq_ids in all_paragraphs:
        stripped = text.strip()
        for ident in seq_ids:
            seq_by_identifier[ident] = seq_by_identifier.get(ident, 0) + 1

        # Detect captions generically (no hardcoded KL Caption style)
        cap_match = _CAPTION_PREFIX_RE.match(stripped)
        style_is_caption = "caption" in style_name.lower()
        seq_caption_kinds = [_canonical_kind(s) for s in seq_ids]
        seq_caption_kind = next((k for k in seq_caption_kinds if k is not None), None)

        if cap_match or (style_is_caption and seq_caption_kind is not None):
            if cap_match:
                kind = _canonical_kind(cap_match.group(1))
                num = int(cap_match.group(2))
            else:
                kind = seq_caption_kind
                num_m = re.search(r"\b(\d+)\b", stripped)
                num = int(num_m.group(1)) if num_m else len(captions[kind or "Figure"]) + 1
            if kind is not None:
                captions[kind].append(num)
                if seq_ids:
                    captions_with_seq += 1
                else:
                    captions_without_seq += 1
            continue

        if hlvl is not None and stripped:
            clean_heading = re.sub(r"^\d+(?:\.\d+)*\.?\s*", "", stripped)
            if fold_tr(clean_heading, ascii_fold=True) in _REF_HEADINGS:
                has_references_section = True
                in_refs = True
                ref_heading_level = hlvl
                continue
            if in_refs and hlvl <= ref_heading_level:
                in_refs = False

        if in_refs:
            if stripped:
                ref_entries.append(stripped)
        elif stripped:
            body_lines.append(stripped)

    if captions_without_seq > 0:
        warnings.append(
            {
                "code": "CAPTION_MISSING_SEQ_FIELD",
                "message": (
                    f"{captions_without_seq} figure/table caption(s) lack dynamic Word SEQ fields."
                ),
            }
        )

    full_body = "\n".join(body_lines)
    # Include body + headers/footers/comments/footnotes/endnotes/core props (NFC-normalized)
    full_docx_lines = _extract_docx_lines(target)
    all_text = unicodedata.normalize(
        "NFC",
        "\n".join([*(t for t, _, _, _ in all_paragraphs if t.strip()), *full_docx_lines]),
    )

    # 1. Figure/Table caption sequence and body-reference consistency
    for kind, nums in captions.items():
        if nums and nums != list(range(1, len(nums) + 1)):
            problems.append(
                {
                    "code": "CAPTION_SEQUENCE_INVALID",
                    "kind": kind,
                    "message": f"{kind} captions are not sequential starting at 1: {nums}.",
                }
            )
        mentioned = {
            int(m.group(1))
            for m in re.finditer(rf"\b{re.escape(kind)}\s+(\d+)\b", full_body, re.IGNORECASE)
        }
        for n in sorted(mentioned - set(nums)):
            problems.append(
                {
                    "code": "MISSING_CAPTION",
                    "kind": kind,
                    "number": n,
                    "message": f"Body references '{kind} {n}', but no matching caption exists.",
                }
            )
        for n in sorted(set(nums) - mentioned):
            item = {
                "code": "UNREFERENCED_CAPTION",
                "kind": kind,
                "number": n,
                "message": f"Caption '{kind} {n}' is never referenced in body text.",
            }
            if draft:
                warnings.append(item)
            else:
                problems.append(item)

    # 2. Placeholders
    for ph_label, rx in _DOCX_PLACEHOLDER_PATTERNS:
        if rx.search(all_text):
            problems.append(
                {
                    "code": "PLACEHOLDER_REMAINING",
                    "marker": ph_label,
                    "message": f"Unresolved placeholder '{ph_label}' found in DOCX.",
                }
            )

    # 3. Synthetic data leaks
    for marker_name, rx in _SYNTHETIC_MARKERS:
        if rx.search(all_text):
            problems.append(
                {
                    "code": "SYNTHETIC_LEAK",
                    "marker": marker_name,
                    "message": f"Synthetic/mock data marker '{marker_name}' leaked into DOCX.",
                }
            )

    # 4. Citations vs References section (and optional catalog — fail-closed if corrupt)
    institution_aliases: dict[str, list[str]] = {}
    catalog: SourceCatalog | None = None
    if workspace is not None:
        if workspace.config_path.is_file():
            try:
                institution_aliases = workspace.load_config().institution_aliases
            except Exception as exc:  # noqa: BLE001
                problems.append(
                    {
                        "code": "WORKSPACE_CONFIG_LOAD_ERROR",
                        "message": f"Failed to load workspace.json for DOCX audit: {exc}",
                    }
                )
        if workspace.catalog_path.is_file():
            try:
                catalog = workspace.load_catalog()
            except Exception as exc:  # noqa: BLE001
                problems.append(
                    {
                        "code": "CATALOG_LOAD_ERROR",
                        "message": f"Failed to load sources/catalog.json for DOCX audit: {exc}",
                    }
                )

    cited_raw = extract_citations(full_body, institution_aliases=institution_aliases)
    cited_norm = {
        (fold_tr(a, ascii_fold=True), y[:4] if y and y[0].isdigit() else y)
        for a, y in cited_raw
    }

    listed_refs: dict[tuple[str, str], str] = {}
    for entry in ref_entries:
        parsed = _parse_reference_entry(entry, institution_aliases=institution_aliases)
        if parsed is not None:
            listed_refs[parsed] = entry

    if has_references_section:
        for key in sorted(cited_norm - set(listed_refs)):
            problems.append(
                {
                    "code": "CITATION_NOT_IN_REFERENCES",
                    "message": (
                        f"In-text citation '{key[0].title()} ({key[1]})' missing from references."
                    ),
                }
            )
        for key in sorted(set(listed_refs) - cited_norm):
            entry_issue = {
                "code": "UNCITED_REFERENCE",
                "message": (
                    f"Reference entry '{key[0].title()} ({key[1]})' is not cited in body text."
                ),
            }
            if draft:
                warnings.append(entry_issue)
            else:
                problems.append(entry_issue)

    if catalog is not None and listed_refs:
        for src in catalog.sources:
            if not src.csl.author:
                continue
            first_name = src.csl.author[0].family or src.csl.author[0].literal or ""
            yr = (
                str(src.csl.issued.date_parts[0][0])
                if src.csl.issued and src.csl.issued.date_parts and src.csl.issued.date_parts[0]
                else ""
            )
            author_key = (
                _resolve_ref_author_key(first_name, institution_aliases=institution_aliases)
                or fold_tr(first_name, ascii_fold=True)
            )
            key = (author_key, yr)
            if key in listed_refs:
                doi = src.identifiers.doi or src.csl.DOI
                if doi and doi.lower() not in listed_refs[key].lower():
                    problems.append(
                        {
                            "code": "REFERENCE_MISSING_DOI",
                            "source_id": src.source_id,
                            "message": (
                                f"Catalog source '{src.source_id}' has DOI '{doi}' missing "
                                "from formatted DOCX reference."
                            ),
                        }
                    )
                if src.evidence_tier not in VERIFIED_EVIDENCE_TIERS and not (
                    src.evidence_tier == EvidenceTier.RETRACTED_BLOCKED
                    and src.verification.allow_retracted_as_subject
                ):
                    problems.append(
                        {
                            "code": "BLOCKED_SOURCE_IN_REFERENCES",
                            "source_id": src.source_id,
                            "message": (
                                f"Blocked source '{src.source_id}' ({src.evidence_tier.value}) "
                                "appears in DOCX references."
                            ),
                        }
                    )

    active_captions = {k: v for k, v in captions.items() if v}
    return {
        "ok": len(problems) == 0,
        "docx": str(target),
        "draft": draft,
        "captions": active_captions,
        "seq_fields": {
            "count": sum(seq_by_identifier.values()),
            "by_identifier": seq_by_identifier,
            "captions_with_seq": captions_with_seq,
            "captions_without_seq": captions_without_seq,
        },
        "citations_count": len(cited_norm),
        "reference_entries": len(ref_entries),
        "problems": problems,
        "warnings": warnings,
    }


__all__ = ["check_docx_report"]
