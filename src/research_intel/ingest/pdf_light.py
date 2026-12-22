"""Tier 1 MIT/Apache-clean PDF ingestion (pypdfium2 + pdfplumber) and quote anchoring.

v2.1 Pure-Python PDF Layout Engine:
- Selective ligature expansion (NO blind NFKC/NFKD; preserves superscripts & fractions)
- Turkish NFC + zero-space alphabetic OT1 diacritic repair + ``(cid:N)`` warning
- Context-aware EOL hyphen repair (``U+FFFE``, ``U+00AD``, ``2209-A``, in-doc compounds)
  with exact ``span_map: list[tuple[int, int]]``
- Adaptive 1-column fast-path gate + geometric XY-Cut++ 2/3-column reading order
- Cross-page running header/footer, verso-recto, page-number, arXiv stamp & margin
  line-number stripping (audited in ``metadata["stripped_boilerplate"]``)
- Hybrid numbered + TR/EN IMRaD + typographic section detection with cross-page spans
- Compact ``page_line_spans`` populating ``SourceSpan.bbox``
- Per-page ``p_page.flush_cache()`` and PDF size/page/char guardrails
- Stage-4 fail-closed ``fuzzy_match`` fallback (``anchor_verified=False`` strictly)
"""

from __future__ import annotations

import difflib
import math
import re
import statistics
import unicodedata
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import pdfplumber
import pypdfium2 as pdfium

from research_intel.core.io_utils import sha256_file
from research_intel.core.text import fold_tr
from research_intel.ingest.models import (
    CanonicalDocument,
    DocumentPage,
    DocumentSection,
    ExtractedTable,
)
from research_intel.schemas.evidence import ParserEngine, SourceSpan

LOW_TEXT_DENSITY_CHARS_PER_PAGE = 80
MAX_PDF_BYTES = 100 * 1024 * 1024  # 100 MiB default guardrail
MAX_PDF_PAGES = 1500
MAX_PDF_CHARS = 10_000_000

# Selective ligature expansion ONLY — never apply blind NFKC/NFKD (protects 10^2, p<10^-4, 1/2).
_LIGATURE_MAP: dict[str, str] = {
    "\ufb00": "ff",
    "\ufb01": "fi",
    "\ufb02": "fl",
    "\ufb03": "ffi",
    "\ufb04": "ffl",
    "\ufb05": "st",
    "\ufb06": "st",
    "\u0132": "IJ",
    "\u0133": "ij",
}

# Zero-space OT1 spacing-accent + base-letter pairs (LaTeX OT1 Turkish PDFs).
_OT1_PREFIX_MAP: dict[tuple[str, str], str] = {
    ("\u00a8", "u"): "ü",
    ("\u00a8", "U"): "Ü",
    ("\u00a8", "o"): "ö",
    ("\u00a8", "O"): "Ö",
    ("\u00b8", "c"): "ç",
    ("\u00b8", "C"): "Ç",
    ("\u00b8", "s"): "ş",
    ("\u00b8", "S"): "Ş",
    ("\u02d8", "g"): "ğ",
    ("\u02d8", "G"): "Ğ",
    ("\u02d9", "I"): "İ",
}
_OT1_SUFFIX_MAP: dict[tuple[str, str], str] = {
    (base, accent): composed for (accent, base), composed in _OT1_PREFIX_MAP.items()
}
_OT1_ACCENTS: frozenset[str] = frozenset({"\u00a8", "\u00b8", "\u02d8", "\u02d9"})
_MATH_NEIGHBORS: frozenset[str] = frozenset("=+-*/<>^_~|")
_HYPHEN_CHARS: frozenset[str] = frozenset({"-", "\u2010", "\u2011"})
_ALL_HYPHEN_DASH_CHARS: frozenset[str] = frozenset({"-", "\u2010", "\u2011", "\u2013", "\u2014"})
_NARROW_PUNCT_CHARS: frozenset[str] = frozenset({"-", "\u2010", "\u2011", "\u2013", "\u2014", ","})
_SOFT_EOL_MARKERS: frozenset[str] = frozenset({"\ufffe", "\x02"})
_TR_COMPOUND_PREFIXES: frozenset[str] = frozenset(
    {"öz", "ön", "son", "yarı", "sosyo", "psiko", "üst", "eş", "çok", "tek"}
)
_FLOATING_HYPHEN_LINE_RE = re.compile(
    r"\r?\n[ \t]*[-\u2010\u2011\u2013\u2014][ \t\-\u2010\u2011\u2013\u2014]*\r?\n[ \t]*"
)

_CID_ARTIFACT_RE = re.compile(r"\(cid:\d+\)")
_IN_DOC_COMPOUND_RE = re.compile(
    r"\b([A-Za-zÇĞİÖŞÜçğıöşü]{2,24})-([A-Za-zÇĞİÖŞÜçğıöşü]{2,24})\b"
)

_NUMBERED_HEADING_RE = re.compile(r"^\s*((?:\d+\.)+\d*|\d+\.)\s+([A-ZÇĞİÖŞÜ][^\n]{1,90})$")
_ROMAN_HEADING_RE = re.compile(
    r"^\s*(X{0,1}(?:IX|IV|V?I{1,3}))\.\s+([A-ZÇĞİÖŞÜ][^\n]{1,90})$"
)
_ARXIV_STAMP_RE = re.compile(
    r"^\s*arXiv:\s*\d{4}\.\d{4,5}(?:v\d+)?(?:\s*\[[^\]]+\])?",
    re.IGNORECASE,
)
_STANDALONE_PAGE_NO_RE = re.compile(
    r"^\s*(?:[-–—]\s*)?(?:\d{1,4}|[ivxlcdm]{1,6}|page\s+\d+(?:\s*(?:of|/)\s*\d+)?|"
    r"sayfa\s+\d+(?:\s*/\s*\d+)?)(?:\s*[-–—])?\s*$",
    re.IGNORECASE,
)
_DIGITS_ONLY_RE = re.compile(r"^\d{1,4}$")

# Curated TR/EN IMRaD unnumbered headings (Turkish-folded, ascii_fold=False).
_IMRAD_UNNUMBERED_HEADINGS: frozenset[str] = frozenset(
    {
        # English
        "abstract",
        "summary",
        "introduction",
        "background",
        "related work",
        "literature review",
        "methods",
        "methodology",
        "materials and methods",
        "experimental setup",
        "experiments",
        "results",
        "findings",
        "results and discussion",
        "discussion",
        "limitations",
        "conclusion",
        "conclusions",
        "conclusions and future work",
        "acknowledgments",
        "acknowledgements",
        "references",
        "bibliography",
        "appendix",
        "appendices",
        "ethics statement",
        "data availability",
        # Turkish
        "özet",
        "öz",
        "giriş",
        "kuramsal çerçeve",
        "literatür taraması",
        "yöntem",
        "materyal ve yöntem",
        "gereç ve yöntem",
        "bulgular",
        "bulgular ve tartışma",
        "tartışma",
        "sınırlılıklar",
        "sonuç",
        "sonuçlar",
        "sonuç ve öneriler",
        "teşekkür",
        "kaynakça",
        "kaynaklar",
        "ekler",
        "etik beyan",
    }
)

# Stage-4 fuzzy_match guardrails.
_FUZZY_MIN_CHARS = 25
_FUZZY_MIN_TOKENS = 5
_FUZZY_MIN_CHAR_RATIO = 0.92
_FUZZY_MIN_TOKEN_OVERLAP = 0.85
_TOKEN_SPAN_RE = re.compile(r"[A-Za-z0-9ÇĞİÖŞÜçğıöşü]+(?:[.,/-][A-Za-z0-9ÇĞİÖŞÜçğıöşü]+)*")
_NUMBER_TOKEN_RE = re.compile(r"(?<![A-Za-z])\d+(?:[.,]\d+)?%?")
_NEGATION_TOKENS: frozenset[str] = frozenset(
    {
        # English
        "not",
        "no",
        "never",
        "none",
        "neither",
        "nor",
        "without",
        "cannot",
        "cant",
        "dont",
        "doesnt",
        "didnt",
        "isnt",
        "arent",
        "wasnt",
        "werent",
        "wont",
        "wouldnt",
        "shouldnt",
        "couldnt",
        "hasnt",
        "havent",
        "hadnt",
        "hardly",
        "scarcely",
        "barely",
        # Turkish (ascii-folded)
        "degil",
        "degildir",
        "degildi",
        "degilse",
        "yok",
        "yoktur",
        "yoktu",
        "hayir",
        "hic",
        "hicbir",
        "asla",
        "olmadan",
        "olmaksizin",
        "etmez",
        "etmedi",
        "bulunmamistir",
        "bulunamamistir",
        "gozlenmemistir",
        "gorulmemistir",
    }
)


@dataclass(slots=True)
class _TextBox:
    """Single top-down geometric text box on a PDF page."""

    x0: float
    top: float
    x1: float
    bottom: float
    text: str

    @property
    def width(self) -> float:
        return max(0.0, self.x1 - self.x0)

    @property
    def height(self) -> float:
        return max(0.0, self.bottom - self.top)


def _clean_cell(value: object) -> str:
    if value is None:
        return ""
    return re.sub(r"\s+", " ", str(value)).strip()


def _extract_compound_lexicon(text: str) -> frozenset[str]:
    """Collect lowercase in-document hyphenated compounds (e.g. ``self-attention``)."""
    compounds: set[str] = set()
    for m in _IN_DOC_COMPOUND_RE.finditer(text):
        left = fold_tr(m.group(1), ascii_fold=False)
        right = fold_tr(m.group(2), ascii_fold=False)
        compounds.add(f"{left}-{right}")
    return frozenset(compounds)


def _should_preserve_eol_hyphen(
    text: str,
    hyphen_pos: int,
    next_word_pos: int,
    compound_lexicon: frozenset[str] | None,
) -> bool:
    """Decide whether an EOL hyphen / ``U+FFFE`` represents a real compound hyphen."""
    # Scan left token
    l_end = hyphen_pos
    while l_end > 0 and text[l_end - 1] in " \t":
        l_end -= 1
    l_start = l_end
    while l_start > 0 and (text[l_start - 1].isalnum()):
        l_start -= 1
    left_tok = text[l_start:l_end]

    # Scan right token
    r_start = next_word_pos
    r_end = r_start
    n = len(text)
    while r_end < n and text[r_end].isalnum():
        r_end += 1
    right_tok = text[r_start:r_end]

    if not left_tok or not right_tok:
        return False

    # 1. Uppercase / digit compounds: 2209-A, COVID-19, UTF-8, GPT-4, IL-6, F1-score
    if any(ch.isdigit() for ch in left_tok) or any(ch.isdigit() for ch in right_tok):
        return True
    if left_tok.isupper() and len(left_tok) >= 2:
        return True
    if right_tok[0].isupper() and (len(right_tok) == 1 or right_tok.isupper()):
        return True

    # 2. In-document compound lexicon (e.g. "self-attention" also seen inline)
    if compound_lexicon:
        candidate = f"{fold_tr(left_tok, ascii_fold=False)}-{fold_tr(right_tok, ascii_fold=False)}"
        if candidate in compound_lexicon:
            return True

    # 3. Common Turkish academic prefix compounds (e.g. yarı-deneysel, öz-düzenleme, ön-test)
    if fold_tr(left_tok, ascii_fold=False) in _TR_COMPOUND_PREFIXES and len(right_tok) >= 2:
        return True

    return False


def _is_zero_space_alpha_context(text: str, start: int, end: int) -> bool:
    """Return True when ``text[start:end]`` sits inside a zero-space alphabetic cluster."""
    prev_ch = text[start - 1] if start > 0 else ""
    next_ch = text[end] if end < len(text) else ""
    if prev_ch in _MATH_NEIGHBORS or next_ch in _MATH_NEIGHBORS:
        return False
    if prev_ch.isdigit() or next_ch.isdigit():
        return False
    return bool(prev_ch.isalpha() or next_ch.isalpha())


def normalize_pdf_text(
    text: str,
    *,
    fold_case: bool = False,
    collapse_whitespace: bool = True,
    preserve_hyphens: bool | None = None,
    compound_lexicon: frozenset[str] | None = None,
    strip_floating_hyphens: bool = False,
    hyphen_mode: Literal["default", "space", "remove"] = "default",
) -> tuple[str, list[tuple[int, int]]]:
    """Normalize PDF text with selective ligatures, Turkish NFC/OT1, and exact ``span_map``.

    NEVER applies blind NFKC/NFKD so superscripts (``10²``, ``p < 10⁻⁴``) and fractions stay
    intact. Returns ``(normalized_text, span_map)`` where ``span_map[k] == (raw_start, raw_end)``.
    """
    out_chars: list[str] = []
    span_map: list[tuple[int, int]] = []
    n = len(text)
    i = 0

    def emit(s: str, raw_start: int, raw_end: int) -> None:
        if fold_case:
            s = fold_tr(s, ascii_fold=True)
        for c in s:
            out_chars.append(c)
            span_map.append((raw_start, raw_end))

    while i < n:
        ch = text[i]

        # 0. Standalone floating hyphen/dash line ("\n-\n" / "\n- -\n" from Word/DergiPark PDFs)
        if strip_floating_hyphens and ch in "\r\n":
            fm = _FLOATING_HYPHEN_LINE_RE.match(text, i)
            if fm is not None:
                if hyphen_mode == "default":
                    if out_chars and out_chars[-1] == " ":
                        out_chars.pop()
                        span_map.pop()
                    emit("-", i, fm.end())
                else:
                    if out_chars and out_chars[-1] != " ":
                        out_chars.append(" ")
                        span_map.append((i, fm.end()))
                i = fm.end()
                continue

        # 1. Soft hyphen (U+00AD): always remove (along with optional EOL whitespace)
        if ch == "\u00ad":
            j = i + 1
            if j < n and text[j] in "\r\n":
                while j < n and text[j] in "\r\n \t":
                    j += 1
            i = j
            continue

        # 2. pypdfium2 EOL hyphen marker (U+FFFE / STX U+0002)
        if ch in _SOFT_EOL_MARKERS:
            j = i + 1
            while j < n and text[j] in "\r\n \t":
                j += 1
            if hyphen_mode == "remove":
                keep = False
            elif hyphen_mode == "space":
                keep = False
                if out_chars and out_chars[-1] != " ":
                    out_chars.append(" ")
                    span_map.append((i, j))
            else:
                keep = (
                    preserve_hyphens
                    if preserve_hyphens is not None
                    else _should_preserve_eol_hyphen(text, i, j, compound_lexicon)
                )
            if keep:
                emit("-", i, i + 1)
            i = j
            continue

        # 3. ASCII/Unicode hyphen at end of line ("word-\nnext" / "2209-\nA")
        if ch in _HYPHEN_CHARS and i + 1 < n:
            k = i + 1
            while k < n and text[k] in " \t":
                k += 1
            if k < n and text[k] in "\r\n":
                j = k
                while j < n and text[j] in "\r\n \t":
                    j += 1
                if j < n and text[j].isalnum():
                    if hyphen_mode == "remove":
                        keep = False
                    elif hyphen_mode == "space":
                        keep = False
                        if out_chars and out_chars[-1] != " ":
                            out_chars.append(" ")
                            span_map.append((i, j))
                    else:
                        keep = (
                            preserve_hyphens
                            if preserve_hyphens is not None
                            else _should_preserve_eol_hyphen(text, i, j, compound_lexicon)
                        )
                    if keep:
                        emit("-", i, i + 1)
                    i = j
                    continue

        # 3b. Inline alphabetic compound hyphen tolerance ("yarı-deneysel" <-> "yarıdeneysel")
        #     Strictly requires letters on both sides so numeric signs/ranges stay untouched.
        if hyphen_mode in {"space", "remove"} and ch in _ALL_HYPHEN_DASH_CHARS:
            prev_ch = text[i - 1] if i > 0 else ""
            next_ch = text[i + 1] if i + 1 < n else ""
            if prev_ch.isalpha() and next_ch.isalpha():
                if hyphen_mode == "space" and out_chars and out_chars[-1] != " ":
                    out_chars.append(" ")
                    span_map.append((i, i + 1))
                i += 1
                continue

        # 4. Selective ligature expansion (NO blind NFKC/NFKD)
        lig = _LIGATURE_MAP.get(ch)
        if lig is not None:
            emit(lig, i, i + 1)
            i += 1
            continue

        # 5. Zero-space alphabetic OT1 diacritic repair (accent + letter or letter + accent)
        if ch in _OT1_ACCENTS and i + 1 < n:
            composed = _OT1_PREFIX_MAP.get((ch, text[i + 1]))
            if composed is not None and _is_zero_space_alpha_context(text, i, i + 2):
                emit(composed, i, i + 2)
                i += 2
                continue
        if i + 1 < n and text[i + 1] in _OT1_ACCENTS:
            composed = _OT1_SUFFIX_MAP.get((ch, text[i + 1]))
            if composed is not None and _is_zero_space_alpha_context(text, i, i + 2):
                emit(composed, i, i + 2)
                i += 2
                continue

        # 6. Turkish/Unicode combining-mark cluster -> NFC (exact raw span preserved)
        if i + 1 < n and unicodedata.combining(text[i + 1]):
            j = i + 1
            while j < n and unicodedata.combining(text[j]):
                j += 1
            cluster = unicodedata.normalize("NFC", text[i:j])
            cluster = cluster.replace("i\u0307", "i")
            emit(cluster, i, j)
            i = j
            continue

        # 7. Whitespace handling
        if collapse_whitespace and ch.isspace():
            if out_chars and out_chars[-1] != " ":
                out_chars.append(" ")
                span_map.append((i, i + 1))
            i += 1
            continue

        emit(ch, i, i + 1)
        i += 1

    if collapse_whitespace and out_chars and out_chars[-1] == " ":
        out_chars.pop()
        span_map.pop()

    return "".join(out_chars), span_map


def _normalize_with_map(
    text: str,
    *,
    fold_case: bool = False,
    preserve_hyphens: bool | None = None,
    compound_lexicon: frozenset[str] | None = None,
) -> tuple[str, list[int]]:
    """Backward-compatible wrapper returning ``(normalized_text, start_index_map)``."""
    norm, span_map = normalize_pdf_text(
        text,
        fold_case=fold_case,
        collapse_whitespace=True,
        preserve_hyphens=preserve_hyphens,
        compound_lexicon=compound_lexicon,
    )
    return norm, [s for s, _ in span_map]


def _clean_page_text_for_storage(
    text: str, *, compound_lexicon: frozenset[str] | None = None
) -> str:
    """Clean extracted page text while preserving line structure (no whitespace collapse)."""
    cleaned, _ = normalize_pdf_text(
        text,
        fold_case=False,
        collapse_whitespace=False,
        preserve_hyphens=None,
        compound_lexicon=compound_lexicon,
    )
    return cleaned


# ---------------------------------------------------------------------------
# Geometric XY-Cut++ Multi-Column Layout Ordering & Boilerplate Stripping
# ---------------------------------------------------------------------------


def _is_narrow_punct_box(box: _TextBox) -> bool:
    stripped = box.text.strip()
    if not stripped or len(stripped) > 2:
        return False
    return all(ch in _NARROW_PUNCT_CHARS for ch in stripped)


def _dedup_overlap_text(prev: _TextBox, box: _TextBox) -> str | None:
    """Return non-overlapping suffix of ``box.text``, or ``None`` if fully duplicated."""
    if box.x0 >= prev.x1 - 0.1:
        return box.text
    if box.x0 >= prev.x0 - 0.5 and box.x1 <= prev.x1 + 0.5 and box.text in prev.text:
        return None
    max_k = min(len(prev.text), len(box.text))
    for k in range(max_k, 0, -1):
        if prev.text.endswith(box.text[:k]):
            remainder = box.text[k:]
            return remainder if remainder else None
    return box.text


def _extract_pdfium_char_runs(
    textpage: Any, width_pt: float, height_pt: float
) -> list[_TextBox] | None:
    """Extract duplicate-free ``_TextBox`` runs via ``count_chars()`` + ``get_charbox()``."""
    count_chars_fn = getattr(textpage, "count_chars", None)
    get_charbox_fn = getattr(textpage, "get_charbox", None)
    get_text_range_fn = getattr(textpage, "get_text_range", None)
    if not (callable(count_chars_fn) and callable(get_charbox_fn) and callable(get_text_range_fn)):
        return None

    n_chars = int(count_chars_fn())
    if n_chars <= 0:
        return []
    full_text = str(get_text_range_fn() or "")
    if len(full_text) != n_chars:
        return None

    col_gap_thresh = max(10.0, 0.02 * width_pt)
    runs: list[_TextBox] = []

    run_chars: list[str] = []
    run_x0 = 0.0
    run_top = 0.0
    run_x1 = 0.0
    run_bottom = 0.0
    run_has_box = False
    run_prev_x0 = 0.0
    run_prev_top = 0.0
    run_prev_x1 = 0.0
    run_prev_bottom = 0.0
    run_is_vertical = False
    pending_space = False

    def flush_run() -> None:
        nonlocal run_chars, run_has_box, run_is_vertical, pending_space
        if run_chars and run_has_box:
            text = "".join(run_chars).strip()
            if text:
                runs.append(
                    _TextBox(
                        x0=round(run_x0, 2),
                        top=round(run_top, 2),
                        x1=round(run_x1, 2),
                        bottom=round(run_bottom, 2),
                        text=text,
                    )
                )
        run_chars = []
        run_has_box = False
        run_is_vertical = False
        pending_space = False

    def start_run(ch: str, cx0: float, ctop: float, cx1: float, cbot: float) -> None:
        nonlocal run_chars, run_x0, run_top, run_x1, run_bottom, run_has_box
        nonlocal run_prev_x0, run_prev_top, run_prev_x1, run_prev_bottom
        nonlocal run_is_vertical, pending_space
        run_chars = [ch]
        run_x0, run_top, run_x1, run_bottom = cx0, ctop, cx1, cbot
        run_prev_x0, run_prev_top, run_prev_x1, run_prev_bottom = cx0, ctop, cx1, cbot
        run_has_box = True
        run_is_vertical = False
        pending_space = False

    for ci, ch in enumerate(full_text):
        if ch in "\r\n":
            flush_run()
            continue
        if ch in _SOFT_EOL_MARKERS:
            if run_chars:
                run_chars.append(ch)
                flush_run()
            continue
        if ch.isspace():
            if run_chars:
                pending_space = True
            continue

        left, bottom, right, top = get_charbox_fn(ci)
        cx0 = float(left)
        cx1 = float(right)
        ctop = max(0.0, height_pt - float(top))
        cbot = max(ctop, height_pt - float(bottom))
        ch_h = max(0.0, cbot - ctop)
        ch_cy = (ctop + cbot) / 2.0
        ch_cx = (cx0 + cx1) / 2.0

        if not run_has_box:
            start_run(ch, cx0, ctop, cx1, cbot)
            continue

        # Detect rotated vertical margin text (e.g. vertical arXiv stamp)
        prev_cx = (run_prev_x0 + run_prev_x1) / 2.0
        prev_w = max(run_prev_x1 - run_prev_x0, 4.0)
        same_x_col = abs(ch_cx - prev_cx) <= max(prev_w, cx1 - cx0, 10.0)
        vert_step = min(abs(run_prev_top - cbot), abs(ctop - run_prev_bottom))
        moving_vertical = (
            same_x_col
            and (cbot <= run_prev_top + 4.0 or ctop >= run_prev_bottom - 4.0)
            and vert_step <= 28.0
        )
        if run_is_vertical:
            if moving_vertical:
                if pending_space:
                    run_chars.append(" ")
                pending_space = False
                run_chars.append(ch)
                run_x0 = min(run_x0, cx0)
                run_x1 = max(run_x1, cx1)
                run_top = min(run_top, ctop)
                run_bottom = max(run_bottom, cbot)
                run_prev_x0, run_prev_top, run_prev_x1, run_prev_bottom = cx0, ctop, cx1, cbot
                continue
            flush_run()
            start_run(ch, cx0, ctop, cx1, cbot)
            continue
        if len(run_chars) == 1 and moving_vertical and run_x0 < 0.16 * width_pt:
            run_is_vertical = True
            if pending_space:
                run_chars.append(" ")
            pending_space = False
            run_chars.append(ch)
            run_x0 = min(run_x0, cx0)
            run_x1 = max(run_x1, cx1)
            run_top = min(run_top, ctop)
            run_bottom = max(run_bottom, cbot)
            run_prev_x0, run_prev_top, run_prev_x1, run_prev_bottom = cx0, ctop, cx1, cbot
            continue

        # Horizontal same-line flow check (Y-band overlap / center tolerance + monotonic X)
        run_h = max(run_bottom - run_top, 4.0)
        run_cy = (run_top + run_bottom) / 2.0
        y_overlap = min(run_bottom, cbot) - max(run_top, ctop)
        min_h = max(min(run_h, ch_h), 4.0)
        is_small_glyph = ch_h < 4.0 or ch in _NARROW_PUNCT_CHARS or ch in ".*'\"`"
        same_y = (
            y_overlap >= 0.45 * min_h
            or abs(ch_cy - run_cy) <= 0.45 * run_h
            or (is_small_glyph and abs(ch_cy - run_cy) <= 0.65 * run_h)
            or (ch_h < 4.0 and y_overlap > 0.0)
        )
        gap_x = cx0 - run_x1
        same_x_flow = (cx0 >= run_x0 - 2.0) and (gap_x < col_gap_thresh)

        if same_y and same_x_flow:
            # PDFium's get_text_range() already inserts real word spaces using exact font
            # advance widths; only synthesize a space on large unspaced horizontal jumps.
            if pending_space or (
                gap_x > max(0.55 * run_h, 4.0)
                and ch not in ".,;:!?)]}"
                and run_chars[-1] not in "([{\"'"
            ):
                run_chars.append(" ")
            pending_space = False
            run_chars.append(ch)
            run_x0 = min(run_x0, cx0)
            run_x1 = max(run_x1, cx1)
            run_top = min(run_top, ctop)
            run_bottom = max(run_bottom, cbot)
            run_prev_x0, run_prev_top, run_prev_x1, run_prev_bottom = cx0, ctop, cx1, cbot
            continue

        flush_run()
        start_run(ch, cx0, ctop, cx1, cbot)

    flush_run()
    return runs


def _extract_pdfium_boxes(
    textpage: Any, width_pt: float, height_pt: float
) -> tuple[list[_TextBox], list[dict[str, Any]]]:
    """Extract top-down ``_TextBox`` items from a ``pypdfium2`` textpage."""
    raw_boxes = _extract_pdfium_char_runs(textpage, width_pt, height_pt)
    if raw_boxes is None:
        raw_boxes = []
        n_rects = textpage.count_rects()
        for idx in range(n_rects):
            left, bottom, right, top = textpage.get_rect(idx)
            raw = textpage.get_text_bounded(left, bottom, right, top) or ""
            text = raw.replace("\r\n", " ").replace("\r", " ").replace("\n", " ").strip()
            if not text:
                continue
            td_top = max(0.0, height_pt - float(top))
            td_bottom = max(td_top, height_pt - float(bottom))
            raw_boxes.append(
                _TextBox(
                    x0=round(float(left), 2),
                    top=round(td_top, 2),
                    x1=round(float(right), 2),
                    bottom=round(td_bottom, 2),
                    text=text,
                )
            )

    boxes: list[_TextBox] = []
    stripped_margin: list[dict[str, Any]] = []
    for box in raw_boxes:
        # Detect vertical arXiv margin stamp (rotated tall narrow box or arXiv stamp in margin)
        is_vertical_stamp = (
            box.height > 2.5 * max(box.width, 1.0) and box.x0 < 0.16 * width_pt
        )
        if _ARXIV_STAMP_RE.match(box.text) and (is_vertical_stamp or box.x0 < 0.16 * width_pt):
            stripped_margin.append({"kind": "arxiv_stamp", "text": box.text})
            continue
        boxes.append(box)

    # Detect margin line numbers (>=3 standalone short integers in outer 10% left/right margin)
    left_margin_nums = [
        b for b in boxes if b.x1 < 0.10 * width_pt and _DIGITS_ONLY_RE.match(b.text)
    ]
    right_margin_nums = [
        b for b in boxes if b.x0 > 0.90 * width_pt and _DIGITS_ONLY_RE.match(b.text)
    ]
    to_drop: set[int] = set()
    for group in (left_margin_nums, right_margin_nums):
        if len(group) >= 3:
            for b in group:
                to_drop.add(id(b))
                stripped_margin.append({"kind": "margin_line_number", "text": b.text})
    if to_drop:
        boxes = [b for b in boxes if id(b) not in to_drop]

    # Merge same-line fragments (e.g. TrueType diacritic rects, floating hyphens, mid-line
    # PDFium breaks) WITHOUT ever merging across column gutters (>= 7.0pt).
    if boxes:
        boxes = _merge_inline_boxes(boxes, max_gap=7.0)

    return boxes, stripped_margin


def _merge_inline_boxes(
    boxes: list[_TextBox], *, max_gap: float | None = None
) -> list[_TextBox]:
    """Cluster boxes into horizontal Y-bands FIRST, then sort strictly by ``x0`` and merge.

    Prevents TrueType Turkish diacritics (``ğ, ı, ş, İ``) and shifted Word/DergiPark hyphens
    (``-``, ``–``, ``—``, ``,``) from tearing onto standalone lines, deduplicates overlapping
    char reads, and applies proportional word-space thresholds (``gap > 0.28 * median_h``).
    """
    if not boxes:
        return []

    # 1. Cluster into horizontal line bands FIRST using vertical overlap / center tolerance.
    #    Process taller body boxes before narrow punctuation so band_cy/band_h reflect real text.
    by_cy = sorted(
        boxes,
        key=lambda b: (
            1 if (_is_narrow_punct_box(b) or b.height < 3.0) else 0,
            (b.top + b.bottom) / 2.0,
            b.x0,
        ),
    )

    bands: list[list[_TextBox]] = []
    # Track representative (top, bottom, cy, height) per band using non-tiny boxes where available
    band_stats: list[list[float]] = []

    for box in by_cy:
        b_cy = (box.top + box.bottom) / 2.0
        is_narrow = _is_narrow_punct_box(box) or box.height < 3.0
        best_idx: int | None = None
        best_dist = float("inf")

        for idx, (b_top, b_bot, band_cy, band_h) in enumerate(band_stats):
            eff_band_h = max(band_h, 4.0)
            min_h = max(min(band_h, box.height), 4.0)
            y_overlap = min(b_bot, box.bottom) - max(b_top, box.top)
            cy_dist = abs(b_cy - band_cy)
            if is_narrow:
                in_band = (
                    cy_dist <= 0.60 * eff_band_h
                    or (y_overlap > 0.0 and y_overlap >= 0.45 * max(min(band_h, box.height), 0.5))
                )
            else:
                in_band = (
                    y_overlap >= 0.45 * min_h
                    or cy_dist <= 0.40 * eff_band_h
                )
            if in_band and cy_dist < best_dist:
                best_dist = cy_dist
                best_idx = idx

        if best_idx is None:
            bands.append([box])
            band_stats.append([box.top, box.bottom, b_cy, max(box.height, 1.0)])
        else:
            bands[best_idx].append(box)
            if not is_narrow:
                non_narrow = [
                    x for x in bands[best_idx] if not (_is_narrow_punct_box(x) or x.height < 3.0)
                ]
                ref = non_narrow or bands[best_idx]
                ntop = min(x.top for x in ref)
                nbot = max(x.bottom for x in ref)
                band_stats[best_idx] = [ntop, nbot, (ntop + nbot) / 2.0, max(nbot - ntop, 1.0)]

    # 2. Within each Y-band, sort strictly by x0, deduplicate overlaps, and merge left-to-right.
    merged: list[_TextBox] = []
    for band in bands:
        band.sort(key=lambda b: (b.x0, b.x1))
        heights = [b.height for b in band if b.height >= 3.0]
        median_char_h = statistics.median(heights) if heights else max(band[0].height, 8.0)
        space_thresh = max(0.28 * median_char_h, 1.6)

        cur = band[0]
        for box in band[1:]:
            gap = box.x0 - cur.x1
            if max_gap is not None and gap >= max_gap:
                merged.append(cur)
                cur = box
                continue

            add_text = _dedup_overlap_text(cur, box)
            if add_text is None:
                cur = _TextBox(
                    x0=min(cur.x0, box.x0),
                    top=min(cur.top, box.top),
                    x1=max(cur.x1, box.x1),
                    bottom=max(cur.bottom, box.bottom),
                    text=cur.text,
                )
                continue

            # Guard against fusing two colliding multi-word column runs (negative gap with
            # zero shared text overlap, e.g. wide left-column line grazing right column).
            if (
                max_gap is not None
                and gap < -2.0
                and add_text == box.text
                and not _is_narrow_punct_box(box)
                and cur.width > 20.0
                and box.width > 20.0
            ):
                merged.append(cur)
                cur = box
                continue

            needs_space = (
                gap > space_thresh
                and not cur.text.endswith((" ", "\t"))
                and not add_text.startswith((" ", "\t", ",", ".", ";", ":", ")", "]", "}"))
                and not (cur.text.endswith("-") and _is_narrow_punct_box(box))
            )
            sep = " " if needs_space else ""
            cur = _TextBox(
                x0=min(cur.x0, box.x0),
                top=min(cur.top, box.top),
                x1=max(cur.x1, box.x1),
                bottom=max(cur.bottom, box.bottom),
                text=(cur.text + sep + add_text).strip(),
            )
        merged.append(cur)

    merged.sort(key=lambda b: (b.top, b.x0))
    return merged


def _is_multicolumn_page(boxes: list[_TextBox], width_pt: float) -> bool:
    """Adaptive 1-column fast-path gate: return True only when multi-column bands exist."""
    if len(boxes) < 4 or width_pt <= 0:
        return False
    sorted_boxes = sorted(boxes, key=lambda b: (b.top, b.x0))
    multi_bands = 0
    total_bands = 0
    i = 0
    n = len(sorted_boxes)
    while i < n:
        band = [sorted_boxes[i]]
        ref = sorted_boxes[i]
        tol = max(ref.height * 0.55, 4.5)
        j = i + 1
        while j < n and abs(sorted_boxes[j].top - ref.top) <= tol:
            band.append(sorted_boxes[j])
            j += 1
        total_bands += 1
        if len(band) >= 2:
            band.sort(key=lambda b: b.x0)
            for a, b in zip(band, band[1:], strict=False):
                gap = b.x0 - a.x1
                gap_center = (a.x1 + b.x0) / 2.0
                if (
                    gap >= max(10.0, 0.02 * width_pt)
                    and 0.20 * width_pt <= gap_center <= 0.80 * width_pt
                ):
                    multi_bands += 1
                    break
        i = j
    return multi_bands >= 3 or (total_bands >= 4 and multi_bands / total_bands >= 0.30)


def _find_x_gutters(
    boxes: list[_TextBox], band_left: float, band_right: float, page_width: float
) -> list[float]:
    """Find vertical gutter X-cut positions using a 1pt vertical-density valley histogram.

    Prefers exact zero-density gutters (``density == 0``), and falls back to tolerating
    ``<= 1`` bridging outlier box (e.g. a centered page number or short header on a 1-page PDF)
    when flanked by dense columns on both sides.
    """
    if len(boxes) < 4 or page_width <= 0:
        return []

    win_lo = max(band_left, 0.20 * page_width)
    win_hi = min(band_right, 0.80 * page_width)
    min_gap = max(8.0, 0.015 * page_width)
    if win_hi - win_lo < min_gap:
        return []

    x_min = int(math.floor(band_left))
    x_max = int(math.ceil(band_right))
    n_bins = max(0, x_max - x_min)
    if n_bins < int(math.ceil(min_gap)):
        return []

    density = [0] * n_bins
    for b in boxes:
        lo_i = max(0, int(math.floor(b.x0)) - x_min)
        hi_i = min(n_bins, int(math.ceil(b.x1)) - x_min)
        for k in range(lo_i, hi_i):
            density[k] += 1

    def _scan_valleys(max_density: int) -> list[float]:
        found: list[float] = []
        idx = 0
        while idx < n_bins:
            if density[idx] <= max_density:
                start = idx
                while idx < n_bins and density[idx] <= max_density:
                    idx += 1
                end = idx
                v_left = float(x_min + start)
                v_right = float(x_min + end)
                gap = v_right - v_left
                mid = (v_left + v_right) / 2.0
                if gap >= min_gap and win_lo <= mid <= win_hi and band_left < mid < band_right:
                    left_peak = max(density[:start], default=0)
                    right_peak = max(density[end:], default=0)
                    if max_density == 0:
                        if left_peak >= 1 and right_peak >= 1:
                            found.append(mid)
                    else:
                        left_boxes = sum(1 for b in boxes if (b.x0 + b.x1) / 2.0 < mid)
                        right_boxes = sum(1 for b in boxes if (b.x0 + b.x1) / 2.0 >= mid)
                        bridging = sum(1 for b in boxes if b.x0 < mid < b.x1)
                        if (
                            left_peak >= 2
                            and right_peak >= 2
                            and left_boxes >= 2
                            and right_boxes >= 2
                            and bridging <= 1
                        ):
                            found.append(mid)
            else:
                idx += 1
        return found

    exact_cuts = _scan_valleys(0)
    if exact_cuts:
        return exact_cuts
    return _scan_valleys(1)


def _xycut_order_with_status(
    boxes: list[_TextBox],
    page_width: float,
    *,
    depth: int = 0,
) -> tuple[list[_TextBox], bool]:
    """Geometric XY-Cut++ ordering returning ``(ordered_boxes, did_xcut)``."""
    if len(boxes) <= 1 or depth >= 6:
        return _merge_inline_boxes(boxes), False

    band_left = min(b.x0 for b in boxes)
    band_right = max(b.x1 for b in boxes)
    band_width = max(band_right - band_left, 1.0)

    # Pre-masking: separate full-width spanning elements (titles, abstracts, wide tables/eqs)
    # that would otherwise bridge the column gutters.
    span_thresh = 0.58 * page_width
    spanning = [b for b in boxes if b.width >= span_thresh]
    non_spanning = [b for b in boxes if b.width < span_thresh]

    if spanning and non_spanning:
        spanning_sorted = sorted(spanning, key=lambda b: (b.top, b.x0))
        ordered_out: list[_TextBox] = []
        any_xcut = False
        y_cursor = -1.0
        for sp in spanning_sorted:
            above = [b for b in non_spanning if y_cursor < (b.top + b.bottom) / 2.0 < sp.top]
            if above:
                sub_ord, sub_cut = _xycut_order_with_status(above, page_width, depth=depth + 1)
                ordered_out.extend(sub_ord)
                any_xcut = any_xcut or sub_cut
            ordered_out.append(sp)
            y_cursor = max(y_cursor, sp.bottom)
        below = [b for b in non_spanning if (b.top + b.bottom) / 2.0 >= y_cursor]
        if below:
            sub_ord, sub_cut = _xycut_order_with_status(below, page_width, depth=depth + 1)
            ordered_out.extend(sub_ord)
            any_xcut = any_xcut or sub_cut
        return ordered_out, any_xcut

    # Try X-cuts (central 20%-80% gutter window)
    if band_width >= 0.40 * page_width:
        x_cuts = _find_x_gutters(boxes, band_left, band_right, page_width)
        if x_cuts:
            bounds = [band_left - 1.0, *x_cuts, band_right + 1.0]
            columns: list[list[_TextBox]] = []
            for lo, hi in zip(bounds, bounds[1:], strict=False):
                col_boxes = [b for b in boxes if lo <= (b.x0 + b.x1) / 2.0 < hi]
                if col_boxes:
                    columns.append(col_boxes)
            if len(columns) >= 2 and all(len(c) >= 1 for c in columns):
                out: list[_TextBox] = []
                for col in columns:
                    sub_ord, _ = _xycut_order_with_status(col, page_width, depth=depth + 1)
                    out.extend(sub_ord)
                return out, True

    return _merge_inline_boxes(boxes), False


def _xycut_order(
    boxes: list[_TextBox],
    page_width: float,
    *,
    depth: int = 0,
) -> list[_TextBox]:
    """Geometric XY-Cut++ pre-masked multi-column reading order (supports 2 & 3 columns)."""
    ordered, _ = _xycut_order_with_status(boxes, page_width, depth=depth)
    return ordered


def _normalize_boilerplate_template(text: str) -> str:
    """Normalize a header/footer candidate so varying page numbers match across pages."""
    cleaned = re.sub(r"\d+", "#", text.strip())
    cleaned = re.sub(r"\s+", " ", cleaned)
    return fold_tr(cleaned, ascii_fold=False)


def _is_heading_like(text: str) -> bool:
    """Return True if a line looks like a real section heading (never strip as boilerplate)."""
    stripped = text.strip()
    if _NUMBERED_HEADING_RE.match(stripped) or _ROMAN_HEADING_RE.match(stripped):
        return True
    if fold_tr(stripped, ascii_fold=False) in _IMRAD_UNNUMBERED_HEADINGS:
        return True
    return False


def _strip_cross_page_boilerplate(
    pages_boxes: list[list[_TextBox]],
    page_sizes: list[tuple[float, float]],
) -> tuple[list[list[_TextBox]], list[dict[str, Any]]]:
    """Strip running headers/footers, verso-recto headers, and standalone page numbers."""
    n_pages = len(pages_boxes)
    if n_pages == 0:
        return pages_boxes, []

    stripped_audit: list[dict[str, Any]] = []
    # Collect header/footer template frequencies across pages (including odd/even parity)
    top_counts: Counter[str] = Counter()
    top_even: Counter[str] = Counter()
    top_odd: Counter[str] = Counter()
    bot_counts: Counter[str] = Counter()
    bot_even: Counter[str] = Counter()
    bot_odd: Counter[str] = Counter()

    for page_idx, (boxes, (_, height_pt)) in enumerate(zip(pages_boxes, page_sizes, strict=True)):
        page_no = page_idx + 1
        seen_top: set[str] = set()
        seen_bot: set[str] = set()
        for box in boxes:
            if _is_heading_like(box.text):
                continue
            tmpl = _normalize_boilerplate_template(box.text)
            if not tmpl or len(tmpl) > 120:
                continue
            if box.top < 0.10 * height_pt and tmpl not in seen_top:
                seen_top.add(tmpl)
                top_counts[tmpl] += 1
                (top_even if page_no % 2 == 0 else top_odd)[tmpl] += 1
            elif box.bottom > 0.90 * height_pt and tmpl not in seen_bot:
                seen_bot.add(tmpl)
                bot_counts[tmpl] += 1
                (bot_even if page_no % 2 == 0 else bot_odd)[tmpl] += 1

    verso_recto_top = {
        t
        for t in (set(top_even) | set(top_odd))
        if n_pages >= 3
        and ((top_even[t] >= 2 and top_odd[t] == 0) or (top_odd[t] >= 2 and top_even[t] == 0))
    }
    repeating_top = {
        t
        for t, c in top_counts.items()
        if t not in verso_recto_top and n_pages >= 2 and c >= max(2, int(n_pages * 0.4))
    }
    repeating_bot = {
        t for t, c in bot_counts.items() if n_pages >= 2 and c >= max(2, int(n_pages * 0.4))
    }

    cleaned_pages: list[list[_TextBox]] = []
    for page_idx, (boxes, (_, height_pt)) in enumerate(zip(pages_boxes, page_sizes, strict=True)):
        page_no = page_idx + 1
        kept: list[_TextBox] = []
        for box in boxes:
            text = box.text.strip()
            in_top = box.top < 0.10 * height_pt
            in_bot = box.bottom > 0.90 * height_pt
            tmpl = _normalize_boilerplate_template(text)

            if n_pages >= 2 and (in_top or in_bot) and _STANDALONE_PAGE_NO_RE.match(text):
                if len(boxes) > 1:
                    stripped_audit.append(
                        {"page_no": page_no, "kind": "page_number", "text": text}
                    )
                    continue
            if in_top and tmpl in repeating_top and not _is_heading_like(text):
                stripped_audit.append(
                    {"page_no": page_no, "kind": "running_header", "text": text}
                )
                continue
            if in_top and tmpl in verso_recto_top and not _is_heading_like(text):
                stripped_audit.append(
                    {"page_no": page_no, "kind": "verso_recto_header", "text": text}
                )
                continue
            if in_bot and tmpl in repeating_bot and not _is_heading_like(text):
                stripped_audit.append(
                    {"page_no": page_no, "kind": "running_footer", "text": text}
                )
                continue
            kept.append(box)
        cleaned_pages.append(kept)

    return cleaned_pages, stripped_audit


def _join_boxes_with_line_spans_meta(
    boxes: list[_TextBox],
    *,
    compound_lexicon: frozenset[str] | None = None,
) -> tuple[str, list[list[float | int]], dict[int, float], set[int]]:
    """Build cleaned page text, ``page_line_spans``, single-line heights, and EOL-merge offsets.

    Each span entry is ``[char_start, char_end, x0, top, x1, bottom]``.
    Cross-column EOL merges cap ``bbox`` to the primary column so bboxes stay column-local,
    and single-line glyph heights are recorded separately from multi-line union heights.
    """
    if not boxes:
        return "", [], {}, set()

    out_parts: list[str] = []
    spans: list[list[float | int]] = []
    single_line_heights: dict[int, float] = {}
    eol_merged_offsets: set[int] = set()
    cursor = 0
    n = len(boxes)
    i = 0

    while i < n:
        box = boxes[i]
        raw_line = box.text
        merged_boxes = [box]
        while i + 1 < n and raw_line:
            last_ch = raw_line[-1]
            next_text = boxes[i + 1].text.lstrip()
            if not next_text or not next_text[0].isalnum():
                break
            if last_ch in _SOFT_EOL_MARKERS:
                combined = raw_line + next_text
                keep = _should_preserve_eol_hyphen(
                    combined, len(raw_line) - 1, len(raw_line), compound_lexicon
                )
                raw_line = raw_line[:-1] + ("-" if keep else "") + next_text
                i += 1
                merged_boxes.append(boxes[i])
            elif last_ch in _HYPHEN_CHARS and len(raw_line) >= 2 and raw_line[-2].isalnum():
                combined = raw_line + "\n" + next_text
                keep = _should_preserve_eol_hyphen(
                    combined, len(raw_line) - 1, len(raw_line) + 1, compound_lexicon
                )
                raw_line = raw_line[:-1] + ("-" if keep else "") + next_text
                i += 1
                merged_boxes.append(boxes[i])
            else:
                break

        cleaned_line = _clean_page_text_for_storage(
            raw_line, compound_lexicon=compound_lexicon
        ).strip()
        if cleaned_line:
            if out_parts:
                out_parts.append("\n")
                cursor += 1
            start = cursor
            out_parts.append(cleaned_line)
            cursor += len(cleaned_line)

            # Cap cross-column bbox union to the primary column (boxes matching first box column)
            first = merged_boxes[0]
            crosses_col = any(
                b.top < first.top - 10.0 or abs(b.x0 - first.x0) > 100.0
                for b in merged_boxes[1:]
            )
            bbox_boxes = (
                [
                    b
                    for b in merged_boxes
                    if b.top >= first.top - 10.0 and abs(b.x0 - first.x0) <= 100.0
                ]
                if crosses_col
                else merged_boxes
            ) or [first]

            x0 = round(min(b.x0 for b in bbox_boxes), 2)
            top = round(min(b.top for b in bbox_boxes), 2)
            x1 = round(max(b.x1 for b in bbox_boxes), 2)
            bottom = round(max(b.bottom for b in bbox_boxes), 2)
            spans.append([start, cursor, x0, top, x1, bottom])
            single_line_heights[start] = round(max(b.height for b in merged_boxes), 2)
            if len(merged_boxes) > 1:
                eol_merged_offsets.add(start)
        i += 1

    return "".join(out_parts), spans, single_line_heights, eol_merged_offsets


def _join_boxes_with_line_spans(
    boxes: list[_TextBox],
    *,
    compound_lexicon: frozenset[str] | None = None,
) -> tuple[str, list[list[float | int]]]:
    """Build cleaned page text and compact ``page_line_spans`` from ordered ``_TextBox`` items."""
    text, spans, _, _ = _join_boxes_with_line_spans_meta(
        boxes, compound_lexicon=compound_lexicon
    )
    return text, spans


# ---------------------------------------------------------------------------
# Hybrid Section Detection (Numbered + TR/EN IMRaD + Typographic)
# ---------------------------------------------------------------------------


def _detect_page_sections(
    page_no: int,
    page_text: str,
    page_offset: int,
    *,
    line_spans: list[list[float | int]] | None = None,
    median_line_height: float | None = None,
    single_line_heights: dict[int, float] | None = None,
    eol_merged_offsets: set[int] | None = None,
) -> list[DocumentSection]:
    """Detect numbered, TR/EN IMRaD, and typographic headings on a single page."""
    sections: list[DocumentSection] = []
    # Map line start offsets to single-line glyph heights (never multi-line EOL union heights)
    height_by_offset: dict[int, float] = {}
    if single_line_heights is not None:
        height_by_offset.update(single_line_heights)
    elif line_spans:
        for entry in line_spans:
            if len(entry) >= 6:
                height_by_offset[int(entry[0])] = float(entry[5]) - float(entry[3])

    merged_offsets = eol_merged_offsets or set()
    pos = 0
    for raw_line in page_text.splitlines(keepends=True):
        stripped = raw_line.strip()
        if (
            pos not in merged_offsets
            and stripped
            and len(stripped) <= 95
            and not stripped.endswith((".", ",", ";", ":"))
            and "http" not in stripped.lower()
        ):
            words = stripped.split()
            matched_id: str | None = None
            matched_level: int | None = None

            # 1. Numbered heading (Arabic): "1. Introduction", "2.1. Methods"
            m = _NUMBERED_HEADING_RE.match(stripped)
            if m:
                prefix = m.group(1).rstrip(".")
                first_num = int(prefix.split(".")[0])
                if first_num <= 25 and len(m.group(2).split()) <= 12:
                    matched_id = f"sec-{prefix}"
                    matched_level = min(prefix.count(".") + 1, 6)

            # 2. Roman-numeral heading: "I. Introduction", "II. Related Work"
            if matched_level is None:
                rm = _ROMAN_HEADING_RE.match(stripped)
                if rm and len(rm.group(2).split()) <= 12:
                    matched_id = f"sec-{rm.group(1).lower()}"
                    matched_level = 1

            # 3. Unnumbered TR/EN IMRaD heading
            if matched_level is None and len(words) <= 6:
                folded = fold_tr(stripped, ascii_fold=False)
                if folded in _IMRAD_UNNUMBERED_HEADINGS:
                    slug = re.sub(r"[^a-z0-9]+", "-", fold_tr(stripped, ascii_fold=True)).strip("-")
                    matched_id = f"sec-{slug or 'imrad'}"
                    matched_level = 1

            # 4. Typographic heading (noticeably taller font than body median)
            if (
                matched_level is None
                and median_line_height is not None
                and median_line_height > 0
                and 1 <= len(words) <= 10
                and "@" not in stripped
                and stripped[0].isupper()
            ):
                line_h = height_by_offset.get(pos)
                if line_h is not None and line_h >= max(median_line_height * 1.22, 10.5):
                    slug = re.sub(r"[^a-z0-9]+", "-", fold_tr(stripped, ascii_fold=True)).strip("-")
                    matched_id = f"sec-typo-{slug[:24] or page_no}"
                    matched_level = 1

            if matched_level is not None:
                sections.append(
                    DocumentSection(
                        section_id=matched_id,
                        title=stripped,
                        level=matched_level,
                        text="",
                        page_no=page_no,
                        char_start=page_offset + pos,
                        char_end=page_offset + pos + len(raw_line),
                    )
                )
        pos += len(raw_line)
    return sections


def _extend_section_spans(sections: list[DocumentSection], total_len: int) -> None:
    """Extend each section's ``char_end`` to the next peer/parent heading (or end of doc)."""
    sections.sort(key=lambda s: (s.char_start if s.char_start is not None else 0, s.level))
    for idx, sec in enumerate(sections):
        if sec.char_start is None:
            continue
        end_pos = total_len
        for nxt in sections[idx + 1 :]:
            if nxt.char_start is not None and nxt.level <= sec.level:
                end_pos = max(sec.char_start, nxt.char_start)
                break
        sec.char_end = max(sec.char_end or sec.char_start, end_pos)


def _validate_pdf_guardrails(target: Path, *, max_bytes: int) -> None:
    """Validate PDF existence, size limit, and ``%PDF-`` magic header before parsing."""
    if not target.is_file():
        raise FileNotFoundError(f"PDF file not found: {target}")
    file_size = target.stat().st_size
    if file_size == 0:
        raise ValueError(f"PDF file is empty: {target.name}")
    if file_size > max_bytes:
        raise ValueError(
            f"PDF file {target.name!r} exceeds maximum allowed size "
            f"({file_size} bytes > {max_bytes} bytes)."
        )
    with target.open("rb") as fh:
        head = fh.read(1024)
    if b"%PDF-" not in head:
        raise ValueError(f"File {target.name!r} does not have a valid %PDF- header.")


def parse_pdf(
    path: Path | str,
    *,
    source_id: str | None = None,
    doc_id: str | None = None,
    extract_tables: bool = True,
    max_bytes: int = MAX_PDF_BYTES,
    max_pages: int = MAX_PDF_PAGES,
    max_chars: int = MAX_PDF_CHARS,
) -> CanonicalDocument:
    """Parse a local PDF using MIT/Apache-clean ``pypdfium2`` + ``pdfplumber``."""
    target = Path(path)
    _validate_pdf_guardrails(target, max_bytes=max_bytes)

    digest = sha256_file(target)
    pages: list[DocumentPage] = []
    all_tables: list[ExtractedTable] = []
    all_sections: list[DocumentSection] = []
    warnings: list[str] = []
    stripped_boilerplate: list[dict[str, Any]] = []
    layout_modes: dict[str, str] = {}

    raw_pdfium_texts: list[str] = []
    page_sizes: list[tuple[float, float]] = []
    raw_boxes_per_page: list[list[_TextBox]] = []
    margin_stripped_per_page: list[list[dict[str, Any]]] = []

    try:
        pdf_doc = pdfium.PdfDocument(str(target))
    except Exception as exc:  # noqa: BLE001
        raise ValueError(f"Malformed or unreadable PDF {target.name!r}: {exc}") from exc

    try:
        n_pages = len(pdf_doc)
        if n_pages > max_pages:
            raise ValueError(
                f"PDF {target.name!r} has {n_pages} pages, exceeding guardrail of {max_pages}."
            )
        for idx in range(n_pages):
            page = pdf_doc[idx]
            try:
                width_pt, height_pt = page.get_size()
                width_f, height_f = float(width_pt), float(height_pt)
                page_sizes.append((width_f, height_f))
                textpage = page.get_textpage()
                try:
                    raw_text = textpage.get_text_range() or ""
                    boxes, margin_stripped = _extract_pdfium_boxes(textpage, width_f, height_f)
                finally:
                    textpage.close()

                for item in margin_stripped:
                    stripped_boilerplate.append({"page_no": idx + 1, **item})

                norm_raw = raw_text.replace("\r\n", "\n").replace("\r", "\n")
                raw_pdfium_texts.append(norm_raw)
                raw_boxes_per_page.append(boxes)
                margin_stripped_per_page.append(margin_stripped)
            finally:
                page.close()
    finally:
        pdf_doc.close()

    # Build in-document compound lexicon from raw text before line joining
    compound_lexicon = _extract_compound_lexicon("\n".join(raw_pdfium_texts))

    # Strip cross-page boilerplate (headers, footers, verso-recto, page numbers) BEFORE
    # _is_multicolumn_page() and _xycut_order() so centered footers / narrow headers
    # never bridge the central column gutter (PDF-05).
    deboilerplate_boxes_per_page, cross_page_stripped = _strip_cross_page_boilerplate(
        raw_boxes_per_page, page_sizes
    )
    stripped_boilerplate.extend(cross_page_stripped)

    cross_stripped_by_page: dict[int, int] = {}
    for entry in cross_page_stripped:
        pno = int(entry.get("page_no", 0))
        cross_stripped_by_page[pno] = cross_stripped_by_page.get(pno, 0) + len(
            re.sub(r"\s+", "", str(entry.get("text", "")))
        )

    cleaned_boxes_per_page: list[list[_TextBox]] = []
    for idx, (boxes, (width_f, _), norm_raw, margin_stripped) in enumerate(
        zip(
            deboilerplate_boxes_per_page,
            page_sizes,
            raw_pdfium_texts,
            margin_stripped_per_page,
            strict=True,
        ),
        start=1,
    ):
        if boxes:
            if _is_multicolumn_page(boxes, width_f):
                ordered, did_xcut = _xycut_order_with_status(boxes, width_f)
                layout_modes[str(idx)] = (
                    "xycut_multicolumn" if did_xcut else "xycut_fallback_1col"
                )
            else:
                ordered = _merge_inline_boxes(boxes)
                layout_modes[str(idx)] = "fast_1col"
            # Page-level pypdfium2 fallback if extraction dropped >25% of text
            raw_non_ws = len(re.sub(r"\s+", "", norm_raw))
            box_non_ws = sum(len(re.sub(r"\s+", "", b.text)) for b in ordered)
            margin_non_ws = sum(
                len(re.sub(r"\s+", "", str(m["text"]))) for m in margin_stripped
            )
            cross_non_ws = cross_stripped_by_page.get(idx, 0)
            if raw_non_ws > 20 and (box_non_ws + margin_non_ws + cross_non_ws) < 0.75 * raw_non_ws:
                cleaned_boxes_per_page.append([])
                layout_modes[str(idx)] = "pypdfium2_raw_fallback"
            else:
                cleaned_boxes_per_page.append(ordered)
        else:
            cleaned_boxes_per_page.append([])
            layout_modes[str(idx)] = "pypdfium2_raw_fallback"

    # Open pdfplumber ONLY when tables are requested OR a page had empty pypdfium2 text
    empty_pages = {i + 1 for i, t in enumerate(raw_pdfium_texts) if not t.strip()}
    plumber_tables_by_page: dict[int, list[ExtractedTable]] = {}
    plumber_fallback_texts: dict[int, str] = {}
    used_plumber_text = False

    if extract_tables or empty_pages:
        try:
            with pdfplumber.open(str(target)) as plumber_pdf:
                table_idx = 0
                for idx, p_page in enumerate(plumber_pdf.pages, start=1):
                    try:
                        if idx in empty_pages:
                            fb = (p_page.extract_text() or "").replace("\r\n", "\n").replace(
                                "\r", "\n"
                            )
                            if fb.strip():
                                plumber_fallback_texts[idx] = fb
                                used_plumber_text = True
                        if extract_tables:
                            raw_tables = p_page.extract_tables() or []
                            page_tbls: list[ExtractedTable] = []
                            for tbl in raw_tables:
                                cleaned_rows = [
                                    [_clean_cell(c) for c in row]
                                    for row in tbl
                                    if row and any(_clean_cell(c) for c in row)
                                ]
                                if not cleaned_rows:
                                    continue
                                headers = cleaned_rows[0]
                                data_rows = cleaned_rows[1:] if len(cleaned_rows) > 1 else []
                                ext = ExtractedTable(
                                    page_no=idx,
                                    table_index=table_idx,
                                    headers=headers,
                                    rows=data_rows,
                                )
                                page_tbls.append(ext)
                                all_tables.append(ext)
                                table_idx += 1
                            plumber_tables_by_page[idx] = page_tbls
                    finally:
                        p_page.flush_cache()
        except Exception as exc:  # noqa: BLE001
            warnings.append(f"pdfplumber table/fallback inspection warning: {exc}")

    # Compute document median line height for typographic heading detection
    all_line_heights: list[float] = [
        b.height for page_boxes in cleaned_boxes_per_page for b in page_boxes if b.height > 1.0
    ]
    median_line_height = statistics.median(all_line_heights) if all_line_heights else None

    cursor = 0
    full_chunks: list[str] = []
    non_ws_total = 0
    page_line_spans: dict[str, list[list[float | int]]] = {}
    cid_count = 0

    for idx, (raw_text, (width_pt, height_pt)) in enumerate(
        zip(raw_pdfium_texts, page_sizes, strict=True), start=1
    ):
        boxes = cleaned_boxes_per_page[idx - 1]
        single_line_heights: dict[int, float] | None = None
        eol_merged_offsets: set[int] = set()
        if idx in plumber_fallback_texts:
            page_text = _clean_page_text_for_storage(
                plumber_fallback_texts[idx], compound_lexicon=compound_lexicon
            )
            spans: list[list[float | int]] = []
        elif boxes:
            page_text, spans, single_line_heights, eol_merged_offsets = (
                _join_boxes_with_line_spans_meta(boxes, compound_lexicon=compound_lexicon)
            )
        else:
            page_text = _clean_page_text_for_storage(raw_text, compound_lexicon=compound_lexicon)
            spans = []

        cid_count += len(_CID_ARTIFACT_RE.findall(page_text))

        if full_chunks:
            cursor += 2  # "\n\n" separator
        start = cursor
        if cursor + len(page_text) > max_chars:
            raise ValueError(
                f"PDF {target.name!r} extracted text exceeds guardrail of {max_chars} characters."
            )
        full_chunks.append(page_text)
        cursor += len(page_text)
        non_ws_total += len(re.sub(r"\s+", "", page_text))
        page_tables = plumber_tables_by_page.get(idx, [])
        if spans:
            page_line_spans[str(idx)] = spans

        pages.append(
            DocumentPage(
                page_no=idx,
                text=page_text,
                char_count=len(page_text),
                char_start=start,
                char_end=cursor,
                width_pt=round(width_pt, 2),
                height_pt=round(height_pt, 2),
                tables=page_tables,
            )
        )
        all_sections.extend(
            _detect_page_sections(
                idx,
                page_text,
                start,
                line_spans=spans,
                median_line_height=median_line_height,
                single_line_heights=single_line_heights,
                eol_merged_offsets=eol_merged_offsets,
            )
        )

    full_text = "\n\n".join(full_chunks)
    _extend_section_spans(all_sections, len(full_text))

    page_count = len(pages)
    avg_chars = (non_ws_total / page_count) if page_count > 0 else 0.0
    low_density = page_count == 0 or avg_chars < LOW_TEXT_DENSITY_CHARS_PER_PAGE
    if low_density:
        warnings.append(
            f"Low text density detected ({avg_chars:.1f} non-whitespace chars/page across "
            f"{page_count} page(s)); PDF may be scanned and require OCR or manual verification."
        )
    if cid_count > 0:
        warnings.append(
            f"Detected {cid_count} unresolved (cid:N) glyph artifact(s); "
            "font ToUnicode CMap may be incomplete."
        )

    backend: ParserEngine = (
        "pdfplumber"
        if (used_plumber_text and not any(t.strip() for t in raw_pdfium_texts))
        else "pypdfium2"
    )
    resolved_doc_id = doc_id or f"doc-pdf-{digest[:12]}"

    metadata: dict[str, Any] = {
        "filename": target.name,
        "avg_non_ws_chars_per_page": round(avg_chars, 2),
        "layout_modes": layout_modes,
        "stripped_boilerplate": stripped_boilerplate,
        "page_line_spans": page_line_spans,
    }
    if cid_count > 0:
        metadata["cid_artifact_count"] = cid_count

    return CanonicalDocument(
        doc_id=resolved_doc_id,
        source_id=source_id,
        doc_sha256=digest,
        parser_backend=backend,
        page_count=page_count,
        pages=pages,
        sections=all_sections,
        full_text=full_text,
        low_text_density_warning=low_density,
        tables=all_tables,
        metadata=metadata,
        warnings=warnings,
    )


# ---------------------------------------------------------------------------
# Section Lookup, Bounding Box Lookup & 4-Stage Quote Anchoring
# ---------------------------------------------------------------------------


def _find_enclosing_section(
    doc: CanonicalDocument,
    *,
    page_no: int,
    full_offset: int,
) -> DocumentSection | None:
    """Find the narrowest enclosing section across pages (fixes BUG-V20-02)."""
    best: DocumentSection | None = None
    best_key: tuple[int, int] | None = None
    for sec in doc.sections:
        if sec.char_start is None or sec.char_end is None:
            continue
        if sec.char_start <= full_offset < sec.char_end:
            span_len = sec.char_end - sec.char_start
            # Prefer narrowest span, then deeper heading level
            candidate_key = (span_len, -sec.level)
            if best_key is None or candidate_key < best_key:
                best = sec
                best_key = candidate_key
    return best


def _lookup_span_bbox(
    doc: CanonicalDocument,
    *,
    page_no: int,
    char_start: int,
    char_end: int,
) -> tuple[float, float, float, float] | None:
    """Compute union bounding box ``(x0, top, x1, bottom)`` from ``metadata['page_line_spans']``."""
    all_spans = doc.metadata.get("page_line_spans")
    if not isinstance(all_spans, dict):
        return None
    page_spans = all_spans.get(str(page_no))
    if not isinstance(page_spans, list):
        return None

    xs0: list[float] = []
    tops: list[float] = []
    xs1: list[float] = []
    bottoms: list[float] = []
    for entry in page_spans:
        if not isinstance(entry, (list, tuple)) or len(entry) < 6:
            continue
        l_start, l_end = int(entry[0]), int(entry[1])
        if l_end > char_start and l_start < char_end:
            xs0.append(float(entry[2]))
            tops.append(float(entry[3]))
            xs1.append(float(entry[4]))
            bottoms.append(float(entry[5]))
    if not xs0:
        return None
    return (round(min(xs0), 2), round(min(tops), 2), round(max(xs1), 2), round(max(bottoms), 2))


def _locate_page_for_offset(doc: CanonicalDocument, full_offset: int) -> DocumentPage:
    """Return the ``DocumentPage`` containing ``full_offset`` in ``doc.full_text``."""
    for page in doc.pages:
        if page.char_start <= full_offset <= page.char_end:
            return page
    return doc.pages[-1] if full_offset > doc.pages[0].char_end else doc.pages[0]


def _extract_numeric_multiset(text: str) -> Counter[str]:
    """Extract normalized numeric tokens for 100% numeric parity checks."""
    nums: list[str] = []
    for m in _NUMBER_TOKEN_RE.finditer(text):
        tok = m.group(0).replace(",", ".")
        nums.append(tok)
    return Counter(nums)


def _extract_negation_multiset(text: str) -> Counter[str]:
    """Extract Turkish/English negation tokens for 100% negation parity checks."""
    folded = fold_tr(text, ascii_fold=True)
    # Strip apostrophes so "don't" -> "dont", "isn't" -> "isnt"
    cleaned = folded.replace("'", "").replace("\u2019", "")
    tokens = re.findall(r"[a-z]+", cleaned)
    return Counter(tok for tok in tokens if tok in _NEGATION_TOKENS)


def _stage4_fuzzy_anchor(
    doc: CanonicalDocument,
    needle: str,
    *,
    compound_lexicon: frozenset[str],
) -> SourceSpan | None:
    """Stage-4 bounded token-window fuzzy fallback (STRICTLY ``anchor_verified=False``).

    Guardrails:
    - ``len(norm_needle) >= 25`` and ``>= 5`` tokens
    - ``char_ratio >= 0.92`` and ``token_overlap >= 0.85``
    - 100% numeric parity and 100% negation parity
    - ALWAYS returns ``anchor_status='fuzzy_match'`` (never verified!)
    """
    norm_needle, _ = normalize_pdf_text(
        needle, fold_case=True, compound_lexicon=compound_lexicon
    )
    if len(norm_needle) < _FUZZY_MIN_CHARS:
        return None
    needle_tokens = _TOKEN_SPAN_RE.findall(norm_needle)
    n_tok = len(needle_tokens)
    if n_tok < _FUZZY_MIN_TOKENS:
        return None

    needle_tok_set = set(needle_tokens)
    needle_nums = _extract_numeric_multiset(needle)
    needle_negs = _extract_negation_multiset(needle)

    norm_full, span_map = normalize_pdf_text(
        doc.full_text, fold_case=True, compound_lexicon=compound_lexicon
    )
    if not norm_full or not span_map:
        return None

    doc_tokens = [(m.group(0), m.start(), m.end()) for m in _TOKEN_SPAN_RE.finditer(norm_full)]
    if len(doc_tokens) < _FUZZY_MIN_TOKENS:
        return None

    best_score = 0.0
    best_overlap = 0.0
    best_span: tuple[int, int] | None = None
    best_excerpt = ""

    min_w = max(_FUZZY_MIN_TOKENS, n_tok - 2)
    max_w = n_tok + 2

    # Pre-filter candidate start positions where token belongs to needle_tok_set
    total_doc_toks = len(doc_tokens)
    for start_idx in range(total_doc_toks):
        if doc_tokens[start_idx][0] not in needle_tok_set:
            continue
        # Quick upper-bound check on maximum window
        hi_end = min(total_doc_toks, start_idx + max_w)
        if hi_end - start_idx < min_w:
            break
        max_window_set = {doc_tokens[k][0] for k in range(start_idx, hi_end)}
        if len(needle_tok_set & max_window_set) / len(needle_tok_set) < 0.75:
            continue

        for w_len in range(min_w, max_w + 1):
            end_idx = start_idx + w_len
            if end_idx > total_doc_toks:
                break
            win_tok_set = {doc_tokens[k][0] for k in range(start_idx, end_idx)}
            overlap = len(needle_tok_set & win_tok_set) / max(len(needle_tok_set), len(win_tok_set))
            if overlap < _FUZZY_MIN_TOKEN_OVERLAP:
                continue

            norm_start = doc_tokens[start_idx][1]
            norm_end = doc_tokens[end_idx - 1][2]
            win_norm = norm_full[norm_start:norm_end]
            ratio = difflib.SequenceMatcher(None, norm_needle, win_norm).ratio()
            if ratio < _FUZZY_MIN_CHAR_RATIO:
                continue

            raw_start = span_map[norm_start][0]
            raw_end = span_map[norm_end - 1][1]
            raw_candidate = doc.full_text[raw_start:raw_end]

            # 100% numeric parity & 100% negation parity (including trailing same-sentence
            # Turkish/English negation token such as "... kararlı değil.")
            if _extract_numeric_multiset(raw_candidate) != needle_nums:
                continue
            if _extract_negation_multiset(raw_candidate) != needle_negs:
                continue
            trailing_clause = doc.full_text[raw_end : raw_end + 32]
            clause_stop = re.split(r"[.!?;:\n]", trailing_clause, maxsplit=1)[0]
            if _extract_negation_multiset(clause_stop):
                continue

            if ratio > best_score:
                best_score = ratio
                best_overlap = overlap
                best_span = (raw_start, raw_end)
                best_excerpt = raw_candidate[:200]

    if best_span is None:
        return None

    full_start, full_end = best_span
    start_page = _locate_page_for_offset(doc, full_start)
    end_page = _locate_page_for_offset(doc, max(full_start, full_end - 1))
    rel_start = max(0, full_start - start_page.char_start)
    rel_end = min(len(start_page.text), max(rel_start, full_end - start_page.char_start))
    sec = _find_enclosing_section(doc, page_no=start_page.page_no, full_offset=full_start)
    bbox = _lookup_span_bbox(
        doc, page_no=start_page.page_no, char_start=rel_start, char_end=rel_end
    )

    page_end: int | None = None
    page_end_char: int | None = None
    if end_page.page_no > start_page.page_no:
        page_end = end_page.page_no
        page_end_char = min(len(end_page.text), max(0, full_end - end_page.char_start))

    return SourceSpan(
        parser_engine=doc.parser_backend,
        doc_sha256=doc.doc_sha256,
        page_no=start_page.page_no,
        bbox=bbox,
        char_start=rel_start,
        char_end=rel_end,
        section_path=sec.title if sec else None,
        xpath=sec.xpath if sec else None,
        anchor_status="fuzzy_match",
        page_end=page_end,
        page_end_char=page_end_char,
        match_score=round(best_score, 4),
        match_diagnostics={
            "stage": "stage4_fuzzy",
            "char_ratio": round(best_score, 4),
            "token_overlap": round(best_overlap, 4),
            "numeric_parity": True,
            "negation_parity": True,
            "candidate_excerpt": best_excerpt,
        },
    )


def anchor_quote(doc: CanonicalDocument, quote: str) -> SourceSpan:
    """Deterministically locate ``quote`` inside ``doc`` and return a ``SourceSpan``.

    Stages:
    1. Exact substring match per page -> ``exact_match`` (``anchor_verified=True``)
    2. Per-page normalized match (ligatures, Turkish NFC/OT1, soft/EOL hyphens) ->
       ``normalized_match`` (``anchor_verified=True``)
    3. Cross-page normalized match on ``full_text`` (reports ``page_end`` / ``page_end_char``) ->
       ``normalized_match`` (``anchor_verified=True``)
    4. Bounded token-window fuzzy fallback with 100% numeric & negation parity ->
       ``fuzzy_match`` (**STRICTLY ``anchor_verified=False``**, fail-closed!)
    5. Otherwise -> ``mismatch`` (``anchor_verified=False``).
    """
    needle = quote.strip()
    if not needle or not doc.pages:
        return SourceSpan(
            parser_engine=doc.parser_backend,
            doc_sha256=doc.doc_sha256,
            page_no=None,
            char_start=None,
            char_end=None,
            anchor_status="mismatch",
        )

    # 1. Exact substring match per page
    for page in doc.pages:
        idx = page.text.find(needle)
        if idx != -1:
            end_idx = idx + len(needle)
            sec = _find_enclosing_section(
                doc, page_no=page.page_no, full_offset=page.char_start + idx
            )
            bbox = _lookup_span_bbox(
                doc, page_no=page.page_no, char_start=idx, char_end=end_idx
            )
            return SourceSpan(
                parser_engine=doc.parser_backend,
                doc_sha256=doc.doc_sha256,
                page_no=page.page_no,
                bbox=bbox,
                char_start=idx,
                char_end=end_idx,
                section_path=sec.title if sec else None,
                xpath=sec.xpath if sec else None,
                anchor_status="exact_match",
            )

    compound_lexicon = _extract_compound_lexicon(doc.full_text)

    # 2. Normalized match per page: context-aware -> hyphen-preserved -> hyphen-joined,
    #    followed by v2.2 floating-hyphen and alphabetic compound-hyphen tolerance.
    stage_configs: list[tuple[bool, bool | None, bool, Literal["default", "space", "remove"]]] = [
        (fold_case, preserve_hyphens, False, "default")
        for fold_case in (False, True)
        for preserve_hyphens in (None, True, False)
    ] + [
        (fold_case, None, True, h_mode)
        for fold_case in (False, True)
        for h_mode in ("default", "space", "remove")
    ]

    for fold_case, preserve_hyphens, strip_floating, h_mode in stage_configs:
        norm_needle, _ = normalize_pdf_text(
            needle,
            fold_case=fold_case,
            preserve_hyphens=preserve_hyphens,
            compound_lexicon=compound_lexicon,
            strip_floating_hyphens=strip_floating,
            hyphen_mode=h_mode,
        )
        if not norm_needle:
            continue
        for page in doc.pages:
            norm_page, span_map = normalize_pdf_text(
                page.text,
                fold_case=fold_case,
                preserve_hyphens=preserve_hyphens,
                compound_lexicon=compound_lexicon,
                strip_floating_hyphens=strip_floating,
                hyphen_mode=h_mode,
            )
            pos = norm_page.find(norm_needle)
            if pos != -1:
                orig_start = span_map[pos][0]
                orig_end = span_map[pos + len(norm_needle) - 1][1]
                sec = _find_enclosing_section(
                    doc,
                    page_no=page.page_no,
                    full_offset=page.char_start + orig_start,
                )
                bbox = _lookup_span_bbox(
                    doc, page_no=page.page_no, char_start=orig_start, char_end=orig_end
                )
                return SourceSpan(
                    parser_engine=doc.parser_backend,
                    doc_sha256=doc.doc_sha256,
                    page_no=page.page_no,
                    bbox=bbox,
                    char_start=orig_start,
                    char_end=orig_end,
                    section_path=sec.title if sec else None,
                    xpath=sec.xpath if sec else None,
                    anchor_status="normalized_match",
                )

    # 3. Cross-page match on full_text (quote straddling a page break)
    for fold_case, preserve_hyphens, strip_floating, h_mode in stage_configs:
        norm_needle, _ = normalize_pdf_text(
            needle,
            fold_case=fold_case,
            preserve_hyphens=preserve_hyphens,
            compound_lexicon=compound_lexicon,
            strip_floating_hyphens=strip_floating,
            hyphen_mode=h_mode,
        )
        if not norm_needle:
            continue
        norm_full, span_map = normalize_pdf_text(
            doc.full_text,
            fold_case=fold_case,
            preserve_hyphens=preserve_hyphens,
            compound_lexicon=compound_lexicon,
            strip_floating_hyphens=strip_floating,
            hyphen_mode=h_mode,
        )
        pos = norm_full.find(norm_needle)
        if pos != -1:
            full_start = span_map[pos][0]
            full_end = span_map[pos + len(norm_needle) - 1][1]
            start_page = _locate_page_for_offset(doc, full_start)
            end_page = _locate_page_for_offset(doc, max(full_start, full_end - 1))
            rel_start = max(0, full_start - start_page.char_start)
            rel_end = min(
                len(start_page.text), max(rel_start, full_end - start_page.char_start)
            )
            sec = _find_enclosing_section(
                doc, page_no=start_page.page_no, full_offset=full_start
            )
            bbox = _lookup_span_bbox(
                doc, page_no=start_page.page_no, char_start=rel_start, char_end=rel_end
            )
            page_end: int | None = None
            page_end_char: int | None = None
            if end_page.page_no > start_page.page_no:
                page_end = end_page.page_no
                page_end_char = min(
                    len(end_page.text), max(0, full_end - end_page.char_start)
                )
            return SourceSpan(
                parser_engine=doc.parser_backend,
                doc_sha256=doc.doc_sha256,
                page_no=start_page.page_no,
                bbox=bbox,
                char_start=rel_start,
                char_end=rel_end,
                section_path=sec.title if sec else None,
                xpath=sec.xpath if sec else None,
                anchor_status="normalized_match",
                page_end=page_end,
                page_end_char=page_end_char,
            )

    # 4. Stage-4 bounded token-window fuzzy fallback (STRICTLY anchor_verified=False)
    fuzzy = _stage4_fuzzy_anchor(doc, needle, compound_lexicon=compound_lexicon)
    if fuzzy is not None:
        return fuzzy

    return SourceSpan(
        parser_engine=doc.parser_backend,
        doc_sha256=doc.doc_sha256,
        page_no=None,
        char_start=None,
        char_end=None,
        anchor_status="mismatch",
    )
