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

import bisect
import ctypes
import difflib
import math
import re
import statistics
import threading
import unicodedata
from collections import Counter, OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import pdfplumber
import pypdfium2 as pdfium
import pypdfium2.raw as pdfium_c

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
PDF_HIDDEN_TEXT_WARNING_CODE = "PDF_HIDDEN_TEXT_INJECTION_DETECTED"

# Stealth zero-width / directional formatting characters stripped as prompt-injection vectors.
_STEALTH_ZERO_WIDTH_CHARS: frozenset[str] = frozenset(
    {"\u200b", "\u200c", "\u200d", "\u200e", "\u200f", "\u2060", "\ufeff"}
)
_STEALTH_ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200f\u2060\ufeff]")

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

# Zero-space OT1 spacing-accent + base-letter pairs (LaTeX OT1 Turkish PDFs, incl. circumflex).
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
    ("\u02c6", "a"): "â",
    ("\u02c6", "A"): "Â",
    ("\u02c6", "i"): "î",
    ("\u02c6", "I"): "Î",
    ("\u02c6", "u"): "û",
    ("\u02c6", "U"): "Û",
}
_OT1_SUFFIX_MAP: dict[tuple[str, str], str] = {
    (base, accent): composed for (accent, base), composed in _OT1_PREFIX_MAP.items()
}
_OT1_ACCENTS: frozenset[str] = frozenset({"\u00a8", "\u00b8", "\u02d8", "\u02d9", "\u02c6"})
_MATH_NEIGHBORS: frozenset[str] = frozenset("=+-*/<>^_~|")
_HYPHEN_CHARS: frozenset[str] = frozenset({"-", "\u2010", "\u2011"})
_ALL_HYPHEN_DASH_CHARS: frozenset[str] = frozenset({"-", "\u2010", "\u2011", "\u2013", "\u2014"})
_NARROW_PUNCT_CHARS: frozenset[str] = frozenset({"-", "\u2010", "\u2011", "\u2013", "\u2014", ","})
_SOFT_EOL_MARKERS: frozenset[str] = frozenset({"\ufffe", "\x02"})

# Curated Turkish academic hyphenated compound prefixes paired with valid right-hand stems
# so non-compound EOL breaks like "son-\nra", "ön-\nce", "tek-\nnoloji", "öz-\ngürlük" join
# cleanly while genuine compounds ("ön-test", "yarı-deneysel", "öz-düzenleme") stay hyphenated.
_TR_COMPOUND_RIGHT_STEMS: dict[str, tuple[str, ...]] = {
    "ön": (
        "test",
        "çalışma",
        "değerlendirme",
        "ölçüm",
        "koşul",
        "bilgi",
        "hazırlık",
        "tarama",
        "görüşme",
        "yargı",
        "izleme",
        "kayıt",
        "rapor",
        "seçim",
        "deneme",
        "analiz",
        "işleme",
        "eğitim",
    ),
    "son": (
        "test",
        "ölçüm",
        "değerlendirme",
        "çalışma",
        "rapor",
        "analiz",
        "kontrol",
        "işleme",
        "durum",
        "ürün",
    ),
    "öz": (
        "düzenleme",
        "yeterlik",
        "yeterlilik",
        "saygı",
        "bildirim",
        "değerlendirme",
        "yönetim",
        "kontrol",
        "denetim",
        "farkındalık",
        "anlayış",
        "şefkat",
        "güven",
        "eleştiri",
        "rapor",
        "algı",
        "bakım",
        "öğrenme",
    ),
    "yarı": (
        "deneysel",
        "yapılandırılmış",
        "otomatik",
        "gözetimli",
        "parametrik",
        "açık",
        "kapalı",
        "iletken",
        "saydam",
        "doğrusal",
        "sonsuz",
        "resmi",
        "bağımsız",
        "sürekli",
        "kesikli",
        "rastgele",
    ),
    "üst": (
        "biliş",
        "düzey",
        "sıra",
        "yapı",
        "veri",
        "dil",
        "sınıf",
        "küme",
        "grup",
        "katman",
        "sınır",
        "ölçek",
    ),
    "eş": (
        "zamanlı",
        "değer",
        "anlı",
        "güdüm",
        "merkezli",
        "yönlü",
        "odaklı",
        "ölçekli",
        "katmanlı",
        "parçalı",
        "düzeyli",
    ),
    "çok": (
        "katmanlı",
        "düzeyli",
        "merkezli",
        "değişkenli",
        "boyutlu",
        "etmenli",
        "faktörlü",
        "yönlü",
        "amaçlı",
        "kültürlü",
        "dilli",
        "modlu",
        "aşamalı",
        "sınıflı",
        "gruplu",
        "ölçekli",
        "disiplinli",
        "katılımcılı",
        "bileşenli",
        "örneklemli",
        "kaynaklı",
    ),
    "tek": (
        "gruplu",
        "merkezli",
        "değişkenli",
        "boyutlu",
        "yönlü",
        "örneklemli",
        "katmanlı",
        "aşamalı",
        "düzeyli",
        "faktörlü",
        "denekli",
        "kör",
        "taraflı",
        "kuyruklu",
        "sınıflı",
        "hücreli",
        "modlu",
        "eksenli",
        "ölçekli",
        "etmenli",
    ),
}
_TR_ALWAYS_COMPOUND_PREFIXES: frozenset[str] = frozenset({"sosyo", "psiko"})

_FLOATING_HYPHEN_LINE_RE = re.compile(
    r"\r?\n[ \t]*[-\u2010\u2011\u2013\u2014][ \t\-\u2010\u2011\u2013\u2014]*\r?\n[ \t]*"
)

_CID_ARTIFACT_RE = re.compile(r"\(cid:\d+\)")
_IN_DOC_COMPOUND_RE = re.compile(
    r"\b([A-Za-zÇĞİÖŞÜçğıöşü]{2,24})-([A-Za-zÇĞİÖŞÜçğıöşü]{2,24})\b"
)

# Supports both dotted ("1. Introduction", "2.1 Methods") and dotless ("1 Introduction") headings.
_NUMBERED_HEADING_RE = re.compile(r"^\s*(\d+(?:\.\d+)*\.?)\s+([A-ZÇĞİÖŞÜ][^\n]{1,90})$")
_ROMAN_HEADING_RE = re.compile(
    r"^\s*(X{0,1}(?:IX|IV|V?I{1,3}))\.\s+([A-ZÇĞİÖŞÜ][^\n]{1,90})$"
)
_APPENDIX_HEADING_RE = re.compile(
    r"^\s*(appendix|ek)\s+([A-Z0-9]{1,4})(?:\s*[:.\-—–]\s*([^\n]{1,80}))?\s*$",
    re.IGNORECASE,
)
_DOTLESS_COUNT_NOUNS: frozenset[str] = frozenset(
    {
        "patients",
        "subjects",
        "participants",
        "studies",
        "samples",
        "trials",
        "items",
        "cases",
        "days",
        "months",
        "years",
        "hours",
        "weeks",
        "papers",
        "records",
        "articles",
        "hospitals",
        "students",
        "katılımcı",
        "öğrenci",
        "hasta",
        "çalışma",
        "örneklem",
        "madde",
        "gün",
        "ay",
        "yıl",
    }
)
_REFERENCES_HEADINGS: frozenset[str] = frozenset(
    {"references", "bibliography", "kaynakça", "kaynaklar", "reference list", "works cited"}
)
_APPENDIX_HEADINGS: frozenset[str] = frozenset(
    {
        "appendix",
        "appendices",
        "ek",
        "ekler",
        "supplementary",
        "supplementary material",
        "supplementary materials",
        "supplemental material",
    }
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
_WS_COLLAPSE_RE = re.compile(r"\s+")
_DIGITS_RUN_RE = re.compile(r"\d+")
_NON_ALNUM_SLUG_RE = re.compile(r"[^a-z0-9]+")
_NON_TR_ALPHA_RE = re.compile(r"[^A-Za-zÇĞİÖŞÜçğıöşü]")

# Bilingual Table/Figure caption & geometric footnote patterns (R23-062).
_CAPTION_LINE_RE = re.compile(
    r"^\s*(?P<prefix>Table|Tablo|Çizelge|Figure|Fig\.|Fig|Şekil|Şek\.)"
    r"\s+(?P<label>(?:[A-Z]\.?)?\d+(?:\.\d+)?[a-z]?)"
    r"\s*(?P<sep>[:.\-—–])\s*(?P<title>.+?)\s*$",
    re.IGNORECASE,
)
_CAPTION_HEADER_ONLY_RE = re.compile(
    r"^\s*(?P<prefix>Table|Tablo|Çizelge|Figure|Fig\.|Fig|Şekil|Şek\.)"
    r"\s+(?P<label>(?:[A-Z]\.?)?\d+(?:\.\d+)?[a-z]?)\s*(?P<sep>[:.\-—–])?\s*$",
    re.IGNORECASE,
)
_CONTINUATION_CAPTION_RE = re.compile(
    r"\(\s*(?:continued|cont\.?|devam[ıi]?|devam\s+ediyor)\s*\)"
    r"|(?:[-—–,:]\s*|\s+)(?:continued|cont\.|devam[ıi])\s*\.?\s*$",
    re.IGNORECASE,
)
_CAPTION_CONT_ONLY_RE = re.compile(
    r"^\s*(?P<prefix>Table|Tablo|Çizelge|Figure|Fig\.|Fig|Şekil|Şek\.)"
    r"\s+(?P<label>(?:[A-Z]\.?)?\d+(?:\.\d+)?[a-z]?)"
    r"\s*(?:[-—–]\s*)?"
    r"(?P<cont>\(\s*(?:continued|cont\.?|devam[ıi]?|devam\s+ediyor)\s*\)"
    r"|(?:continued|cont\.|devam[ıi]))"
    r"(?:\s*(?P<sep>[:.\-—–])\s*(?P<title>.+?))?\s*$",
    re.IGNORECASE,
)
_TABLE_CAPTION_PREFIXES: frozenset[str] = frozenset({"table", "tablo", "çizelge"})
_FOOTNOTE_MARKER_RE = re.compile(
    r"^\s*(?:"
    r"[¹²³⁴⁵⁶⁷⁸⁹⁰]+\s*\S"
    r"|[*†‡§¶#]+\s*\S"
    r"|\d{1,2}(?:[.)]|\s+(?=[A-ZÇĞİÖŞÜa-zçğıöşü]))"
    r"|(?:Note|Notes|Not|Notlar|Source|Kaynak|Corresponding\s+author|Sorumlu\s+yazar)\s*[:.]"
    r")",
    re.IGNORECASE,
)
_BOOKTABS_TABLE_SETTINGS: dict[str, Any] = {
    "vertical_strategy": "text",
    "horizontal_strategy": "text",
    "snap_tolerance": 3,
    "min_words_vertical": 2,
    "min_words_horizontal": 2,
}

# Bounded structured PDF References / Kaynakça extraction patterns.
_MAX_PDF_REF_LINES = 4000
_MAX_PDF_PARSED_REFERENCES = 500
_MAX_PDF_REF_ENTRY_LINES = 12
_MAX_PDF_REF_RAW_CHARS = 1000
_PDF_REF_NUM_START_RE = re.compile(
    r"^\s*(?:\[(?P<bnum>\d{1,4})\]|(?P<dnum>\d{1,4})\.(?!\d))\s+(?P<rest>\S.*)$"
)
_PDF_REF_AUTHOR_START_RE = re.compile(
    r"^\s*[A-ZÇĞİÖŞÜ][A-Za-zÇĞİÖŞÜçğıöşü'\-]{1,28}"
    r"(?:\s+[A-ZÇĞİÖŞÜ][A-Za-zÇĞİÖŞÜçğıöşü'\-]{1,20})?"
    r"(?:,\s+[A-ZÇĞİÖŞÜ]|\s+(?:et\s+al\.|ve\s+diğ\.))"
)
_PDF_REF_INST_START_RE = re.compile(
    r"^\s*[A-ZÇĞİÖŞÜ][A-Za-z0-9ÇĞİÖŞÜçğıöşü'\- ]{1,55}\(\s*(?:18|19|20)\d{2}[a-z]?\s*\)"
)
_PDF_REF_DOI_RE = re.compile(
    r"(?:https?://(?:dx\.)?doi\.org/|doi\s*:\s*)?(10\.\d{4,9}/[^\s\"<>\]\[}{]+)",
    re.IGNORECASE,
)
_PDF_REF_ARXIV_RE = re.compile(
    r"(?:arXiv\s*:\s*|arxiv\.org/(?:abs|pdf)/)"
    r"((?:\d{4}\.\d{4,5}|[a-z][a-z\-]+(?:\.[A-Z]{2})?/\d{7})(?:v\d+)?)",
    re.IGNORECASE,
)
_PDF_REF_PAREN_YEAR_RE = re.compile(r"\(((?:18|19|20)\d{2})[a-z]?\)")
_PDF_REF_YEAR_RE = re.compile(r"(?<!\d)((?:18|19|20)\d{2})(?!\d)")
_PDF_REF_FIRST_AUTHOR_RE = re.compile(
    r"^(?:(?:\[\d{1,4}\]|\d{1,4}\.)\s+)?"
    r"([A-ZÇĞİÖŞÜ][A-Za-zÇĞİÖŞÜçğıöşü'\-]{1,30})"
    r"(?:,|\s+(?:et\s+al\.|ve\s+diğ\.|[A-ZÇĞİÖŞÜ]\.))"
)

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
_NUMBER_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9)])"
    r"(?:(?P<sign>[-\u2212])(?=\d))?"
    r"(?P<mantissa>\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:[.,]\d+)?)"
    r"(?P<sci>(?:[eE][+\-\u2212]?\d+)|(?:\s*[×x]\s*10(?:\^?[+\-\u2212]?\d+|[⁻⁺]?[⁰¹²³⁴⁵⁶⁷⁸⁹]+)))?"
    r"(?P<sup_exp>[⁻⁺]?[⁰¹²³⁴⁵⁶⁷⁸⁹]+)?"
    r"(?P<pct>%)?"
)
_SUPERSCRIPT_TRANS = str.maketrans("⁰¹²³⁴⁵⁶⁷⁸⁹⁻⁺", "0123456789-+")
_CONTRASTIVE_CLAUSE_RE = re.compile(
    r"[.!?;:\n]|,\s*(?:unlike|whereas|however|although|but|yet|while|"
    r"ancak|oysa|fakat|lakin|buna\s+karşın|öte\s+yandan)\b",
    re.IGNORECASE,
)
_TR_NEG_VERB_RE = re.compile(
    r"^[a-z]{2,}(?:"
    r"(?:ma|me)(?:mis(?:tir|ti|lar|ler)?|"
    r"d(?:i|ik|ilar|iler|igi|igini|igindan|ikca)|"
    r"z(?:lar|ler|sa|se|di|dir)?|"
    r"y(?:an|en)(?:lar|ler)?|"
    r"y(?:acak|ecek)(?:tir|ti|lar|ler)?|"
    r"m(?:akta|ekte)(?:dir)?|"
    r"(?:masi|mesi|mali|meli|malidir|melidir))|"
    r"(?:mi|mu)yor(?:du|dur|lar|sa)?"
    r")$"
)
_TR_NEG_VERB_ALLOWLIST: frozenset[str] = frozenset(
    {"umuyor", "emiyor", "gomuyor", "umuyordu", "emiyordu", "gomuyordu"}
)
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
    return _WS_COLLAPSE_RE.sub(" ", str(value)).strip()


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

    # 1. Digit compounds (2209-A, COVID-19, UTF-8, GPT-4, IL-6, F1-score)
    if any(ch.isdigit() for ch in left_tok) or any(ch.isdigit() for ch in right_tok):
        return True

    # 2. Single uppercase suffix letter (Type-A, Vitamin-D) or short acronym + lowercase/mixed
    #    word (BERT-based, DNA-binding). Wrapped ALL-CAPS words like "TÜBİ-\nTAK" or
    #    "INTERNA-\nTIONAL" join cleanly without keeping the EOL hyphen (R23-036).
    if len(right_tok) == 1 and right_tok.isupper():
        return True
    if left_tok.isupper() and 2 <= len(left_tok) <= 5 and not right_tok.isupper():
        return True

    left_folded = fold_tr(left_tok, ascii_fold=False)
    right_folded = fold_tr(right_tok, ascii_fold=False)

    # 3. In-document compound lexicon (e.g. "self-attention" also seen inline)
    if compound_lexicon and f"{left_folded}-{right_folded}" in compound_lexicon:
        return True

    # 4. Curated Turkish academic prefix compounds (R23-036):
    #    Avoids corrupting common EOL breaks ("son-ra", "ön-ce", "tek-noloji", "öz-gürlük").
    if left_folded in _TR_ALWAYS_COMPOUND_PREFIXES and len(right_folded) >= 3:
        return True
    valid_stems = _TR_COMPOUND_RIGHT_STEMS.get(left_folded)
    if valid_stems is not None and any(right_folded.startswith(stem) for stem in valid_stems):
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


_NBSP_SPACES: frozenset[str] = frozenset({"\u00a0", "\u2009", "\u202f"})
_SAFE_ASCII_CHUNK_RE = re.compile(
    r"[A-Za-z0-9.,;:!?()\[\]{}/+=*%$&@#_~|]+"
    r"(?: [A-Za-z0-9.,;:!?()\[\]{}/+=*%$&@#_~|]+)*"
)
_FOLD_PUNCT_MAP: dict[str, str] = {
    "\u2212": "-",
    "\u201c": '"',
    "\u201d": '"',
    "\u2018": "'",
    "\u2019": "'",
}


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
    out_append = out_chars.append
    out_extend = out_chars.extend
    map_append = span_map.append
    map_extend = span_map.extend
    combining_fn = unicodedata.combining
    lig_get = _LIGATURE_MAP.get
    safe_match = _SAFE_ASCII_CHUNK_RE.match
    n = len(text)
    i = 0

    def emit(s: str, raw_start: int, raw_end: int) -> None:
        if fold_case:
            if len(s) == 1:
                o = ord(s)
                if o < 128:
                    out_append(s.lower() if 65 <= o <= 90 else s)
                    map_append((raw_start, raw_end))
                    return
                mapped = _FOLD_PUNCT_MAP.get(s)
                if mapped is not None:
                    out_append(mapped)
                    map_append((raw_start, raw_end))
                    return
            s = fold_tr(s, ascii_fold=True)
        for c in s:
            out_append(c)
            map_append((raw_start, raw_end))

    while i < n:
        # Fast C-level path for contiguous safe ASCII sentences (single internal spaces only).
        m_safe = safe_match(text, i)
        if m_safe is not None:
            end = m_safe.end()
            # Back off 1 char if immediately followed by non-ASCII (potential combining/OT1 accent).
            if end < n and ord(text[end]) >= 128:
                end -= 1
            if end > i:
                chunk = text[i:end]
                if fold_case:
                    chunk = chunk.lower()
                out_extend(chunk)
                map_extend(zip(range(i, end), range(i + 1, end + 1), strict=True))
                i = end
                continue

        ch = text[i]

        # 0a. Strip stealth zero-width Unicode chars (R23-059)
        if ch in _STEALTH_ZERO_WIDTH_CHARS:
            i += 1
            continue

        # 0b. Standalone floating hyphen/dash line ("\n-\n" / "\n- -\n" from Word/DergiPark PDFs)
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
                        out_append(" ")
                        map_append((i, fm.end()))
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
                    out_append(" ")
                    map_append((i, j))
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
                            out_append(" ")
                            map_append((i, j))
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
                    out_append(" ")
                    map_append((i, i + 1))
                i += 1
                continue

        # 4. Selective ligature expansion (NO blind NFKC/NFKD)
        lig = lig_get(ch)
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
        if i + 1 < n and combining_fn(text[i + 1]):
            j = i + 1
            while j < n and combining_fn(text[j]):
                j += 1
            cluster = unicodedata.normalize("NFC", text[i:j])
            cluster = cluster.replace("i\u0307", "i")
            emit(cluster, i, j)
            i = j
            continue

        # 7. Whitespace handling (exact run span [i, k]; normalize NBSP/thin space in storage)
        if ch.isspace():
            if collapse_whitespace:
                k = i + 1
                while k < n and text[k].isspace():
                    k += 1
                if out_chars and out_chars[-1] != " ":
                    out_append(" ")
                    map_append((i, k))
                i = k
                continue
            if ch in _NBSP_SPACES:
                out_append(" ")
                map_append((i, i + 1))
                i += 1
                continue

        emit(ch, i, i + 1)
        i += 1

    if collapse_whitespace and out_chars and out_chars[-1] == " ":
        out_chars.pop()
        span_map.pop()

    return "".join(out_chars), span_map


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


def _get_page_crop_box(
    page: Any, width_pt: float, height_pt: float
) -> tuple[float, float, float, float]:
    """Return visible PDF page bounds ``(left, bottom, right, top)`` in bottom-up coords."""
    for method_name in ("get_cropbox", "get_mediabox", "get_bbox"):
        fn = getattr(page, method_name, None)
        if callable(fn):
            try:
                box = fn()
                if box and len(box) == 4:
                    l_pt, b_pt, r_pt, t_pt = (
                        float(box[0]),
                        float(box[1]),
                        float(box[2]),
                        float(box[3]),
                    )
                    if r_pt > l_pt and t_pt > b_pt:
                        return (l_pt, b_pt, r_pt, t_pt)
            except Exception:  # noqa: BLE001
                continue
    return (0.0, 0.0, width_pt, height_pt)


def _inspect_page_graphics(
    page: Any,
    height_pt: float,
    *,
    width_pt: float = 0.0,
) -> tuple[
    list[tuple[float, float, float, float, int, int, int, int]],
    bool,
    list[tuple[float, float, float, float]],
    list[tuple[float, float, float, float]],
]:
    """Single-pass PDFium graphic inspection: filled paths, table fast-gate, H-rules, & figures.

    Returns ``(filled_paths, has_graphical_paths, horizontal_rules_td, figure_boxes_td)`` where:
    - ``filled_paths`` holds opaque/translucent filled path boxes + RGBA for bg-match detection.
    - ``has_graphical_paths`` is ``False`` on pure-prose pages lacking vector paths/forms (R23-050).
    - ``horizontal_rules_td`` lists thin horizontal rules ``(x0, top, x1, bottom)`` in top-down
      page coordinates for geometric footnote separator & booktabs detection (R23-062).
    - ``figure_boxes_td`` lists wide stroked figure/table frames and embedded raster images in
      top-down coordinates for XY-Cut++ pre-masking (excluding full-page decorative borders).
    """
    get_objects_fn = getattr(page, "get_objects", None)
    if not callable(get_objects_fn):
        return [], True, [], []

    filled: list[tuple[float, float, float, float, int, int, int, int]] = []
    h_rules_td: list[tuple[float, float, float, float]] = []
    figure_boxes_td: list[tuple[float, float, float, float]] = []
    has_graphical_paths = False
    min_fig_w = max(180.0, 0.45 * width_pt) if width_pt > 0.0 else 180.0
    try:
        for obj in get_objects_fn(filter=[pdfium_c.FPDF_PAGEOBJ_PATH]):
            has_graphical_paths = True
            fm = ctypes.c_int()
            st = ctypes.c_int()
            if not pdfium_c.FPDFPath_GetDrawMode(obj.raw, ctypes.byref(fm), ctypes.byref(st)):
                continue
            bounds = obj.get_bounds()
            if not (bounds and len(bounds) == 4):
                continue
            bx0, by0, bx1, by1 = (
                float(bounds[0]),
                float(bounds[1]),
                float(bounds[2]),
                float(bounds[3]),
            )
            bw = bx1 - bx0
            bh = by1 - by0
            if fm.value != 0 and bw > 0.0 and bh > 0.0:
                r, g, b, a = ctypes.c_uint(), ctypes.c_uint(), ctypes.c_uint(), ctypes.c_uint()
                if (
                    pdfium_c.FPDFPageObj_GetFillColor(
                        obj.raw, ctypes.byref(r), ctypes.byref(g), ctypes.byref(b), ctypes.byref(a)
                    )
                    and a.value > 8
                ):
                    filled.append((bx0, by0, bx1, by1, r.value, g.value, b.value, a.value))
            if (fm.value != 0 or st.value != 0) and bw >= 15.0 and bh <= 6.0:
                td_top = max(0.0, height_pt - by1)
                td_bot = max(td_top, height_pt - by0)
                h_rules_td.append(
                    (round(bx0, 2), round(td_top, 2), round(bx1, 2), round(td_bot, 2))
                )
            elif (
                st.value != 0
                and bw >= min_fig_w
                and bh >= 24.0
                and not (
                    (width_pt > 0.0 and bw >= 0.92 * width_pt and bh >= 0.78 * height_pt)
                    or (height_pt > 0.0 and bh >= 0.80 * height_pt)
                )
            ):
                td_top = max(0.0, height_pt - by1)
                td_bot = max(td_top, height_pt - by0)
                figure_boxes_td.append(
                    (round(bx0, 2), round(td_top, 2), round(bx1, 2), round(td_bot, 2))
                )

        image_type = getattr(pdfium_c, "FPDF_PAGEOBJ_IMAGE", None)
        if image_type is not None:
            for img_obj in get_objects_fn(filter=[image_type]):
                bounds = img_obj.get_bounds()
                if not (bounds and len(bounds) == 4):
                    continue
                bx0, by0, bx1, by1 = (
                    float(bounds[0]),
                    float(bounds[1]),
                    float(bounds[2]),
                    float(bounds[3]),
                )
                bw = bx1 - bx0
                bh = by1 - by0
                if (
                    bw >= min_fig_w
                    and bh >= 24.0
                    and not (
                        (width_pt > 0.0 and bw >= 0.94 * width_pt and bh >= 0.80 * height_pt)
                        or (height_pt > 0.0 and bh >= 0.82 * height_pt)
                    )
                ):
                    td_top = max(0.0, height_pt - by1)
                    td_bot = max(td_top, height_pt - by0)
                    figure_boxes_td.append(
                        (round(bx0, 2), round(td_top, 2), round(bx1, 2), round(td_bot, 2))
                    )

        if not has_graphical_paths:
            for _ in get_objects_fn(filter=[pdfium_c.FPDF_PAGEOBJ_FORM]):
                has_graphical_paths = True
                break
    except Exception:  # noqa: BLE001
        return filled, True, h_rules_td, figure_boxes_td
    return filled, has_graphical_paths, h_rules_td, figure_boxes_td


def _bg_rgb_at(
    cx: float,
    cy: float,
    filled_paths: list[tuple[float, float, float, float, int, int, int, int]],
) -> tuple[int, int, int]:
    """Return effective background RGB behind PDF bottom-up point ``(cx, cy)`` (default white)."""
    for bx0, by0, bx1, by1, r, g, b, a in reversed(filled_paths):
        if bx0 <= cx <= bx1 and by0 <= cy <= by1:
            if a >= 250:
                return (r, g, b)
            alpha = a / 255.0
            inv = 1.0 - alpha
            return (
                int(round(r * alpha + 255.0 * inv)),
                int(round(g * alpha + 255.0 * inv)),
                int(round(b * alpha + 255.0 * inv)),
            )
    return (255, 255, 255)


def _color_hidden_reason(
    r: int, g: int, b: int, a: int, bg_rgb: tuple[int, int, int]
) -> str | None:
    """Return hidden reason string if RGBA text is invisible on ``bg_rgb``, else ``None``."""
    if a <= 8:
        return "transparent_text"
    alpha = a / 255.0
    inv = 1.0 - alpha
    eff_r = r * alpha + bg_rgb[0] * inv
    eff_g = g * alpha + bg_rgb[1] * inv
    eff_b = b * alpha + bg_rgb[2] * inv
    if (
        abs(eff_r - bg_rgb[0]) <= 10.0
        and abs(eff_g - bg_rgb[1]) <= 10.0
        and abs(eff_b - bg_rgb[2]) <= 10.0
    ):
        if bg_rgb[0] >= 245 and bg_rgb[1] >= 245 and bg_rgb[2] >= 245:
            return "white_on_white"
        return "background_matched_color"
    return None


def _extract_pdfium_char_runs(
    textpage: Any,
    width_pt: float,
    height_pt: float,
    *,
    raw_text: str | None = None,
    crop_box: tuple[float, float, float, float] | None = None,
    filled_paths: list[tuple[float, float, float, float, int, int, int, int]] | None = None,
) -> tuple[list[_TextBox] | None, list[dict[str, Any]], str]:
    """Extract duplicate-free visible ``_TextBox`` runs and strip hidden prompt-injection spans."""
    count_chars_fn = getattr(textpage, "count_chars", None)
    get_charbox_fn = getattr(textpage, "get_charbox", None)
    get_text_range_fn = getattr(textpage, "get_text_range", None)
    if not (callable(count_chars_fn) and callable(get_charbox_fn)):
        fallback_raw = raw_text or ""
        return None, [], _STEALTH_ZERO_WIDTH_RE.sub("", fallback_raw)

    n_chars = int(count_chars_fn())
    if n_chars <= 0:
        return [], [], ""
    if raw_text is not None:
        full_text = raw_text
    elif callable(get_text_range_fn):
        full_text = str(get_text_range_fn() or "")
    else:
        return None, [], ""
    if len(full_text) != n_chars:
        return None, [], _STEALTH_ZERO_WIDTH_RE.sub("", full_text)

    clip_l, clip_b, clip_r, clip_t = crop_box or (0.0, 0.0, width_pt, height_pt)
    bg_paths = filled_paths or []
    tp_raw = getattr(textpage, "raw", None)

    # Cache per-TextObject (font_size, render_mode, fill_rgba, stroke_rgba) and resolved
    # page-invariant hidden status (dict[int, str | None]) so PDFium FFI lookups stay O(objects).
    obj_style_cache: dict[
        int,
        tuple[float, int, tuple[int, int, int, int] | None, tuple[int, int, int, int] | None],
    ] = {}
    obj_hidden_cache: dict[int, str | None] = {}
    rm_invisible: tuple[int, ...]
    rm_stroke: tuple[int, ...]
    rm_fill_stroke: tuple[int, ...]
    rm_needs_stroke: tuple[int, ...]
    if tp_raw is not None:
        rm_invisible = (
            int(pdfium_c.FPDF_TEXTRENDERMODE_INVISIBLE),
            int(pdfium_c.FPDF_TEXTRENDERMODE_CLIP),
        )
        rm_stroke = (
            int(pdfium_c.FPDF_TEXTRENDERMODE_STROKE),
            int(pdfium_c.FPDF_TEXTRENDERMODE_STROKE_CLIP),
        )
        rm_fill_stroke = (
            int(pdfium_c.FPDF_TEXTRENDERMODE_FILL_STROKE),
            int(pdfium_c.FPDF_TEXTRENDERMODE_FILL_STROKE_CLIP),
        )
        rm_needs_stroke = (*rm_stroke, *rm_fill_stroke)
        rm_unknown = int(pdfium_c.FPDF_TEXTRENDERMODE_UNKNOWN)
    else:
        rm_invisible = ()
        rm_stroke = ()
        rm_fill_stroke = ()
        rm_needs_stroke = ()
        rm_unknown = -1

    bg_palette: tuple[tuple[int, int, int], ...] = (
        tuple(
            {
                (255, 255, 255),
                *(
                    (r, g, b)
                    if a >= 250
                    else (
                        int(round(r * (a / 255.0) + 255.0 * (1.0 - a / 255.0))),
                        int(round(g * (a / 255.0) + 255.0 * (1.0 - a / 255.0))),
                        int(round(b * (a / 255.0) + 255.0 * (1.0 - a / 255.0))),
                    )
                    for _, _, _, _, r, g, b, a in bg_paths
                ),
            }
        )
        if bg_paths
        else ((255, 255, 255),)
    )

    def _eval_color_hidden(
        rm: int,
        fill_rgba: tuple[int, int, int, int] | None,
        stroke_rgba: tuple[int, int, int, int] | None,
        bg_rgb: tuple[int, int, int],
    ) -> str | None:
        if rm in rm_stroke:
            return _color_hidden_reason(*stroke_rgba, bg_rgb) if stroke_rgba is not None else None
        if rm in rm_fill_stroke:
            if fill_rgba is not None and stroke_rgba is not None:
                f_hid = _color_hidden_reason(*fill_rgba, bg_rgb)
                s_hid = _color_hidden_reason(*stroke_rgba, bg_rgb)
                if f_hid is not None and s_hid is not None:
                    return f_hid
            return None
        if fill_rgba is not None:
            return _color_hidden_reason(*fill_rgba, bg_rgb)
        return None

    def _char_hidden_reason(
        ci: int, left: float, bottom: float, right: float, top: float
    ) -> str | None:
        # 1. Off-page / outside cropbox/mediabox (zero overlap with visible page bounds)
        if right <= clip_l or left >= clip_r or top <= clip_b or bottom >= clip_t:
            return "outside_cropbox"
        if tp_raw is None:
            return None
        try:
            tobj = pdfium_c.FPDFText_GetTextObject(tp_raw, ci)
            oid = int(ctypes.cast(tobj, ctypes.c_void_p).value or 0) if tobj else 0
            if oid and oid in obj_hidden_cache:
                return obj_hidden_cache[oid]

            style = obj_style_cache.get(oid) if oid else None
            if style is None:
                # 2. Micro-font / zero-size hidden text (font_size < 1.0 pt)
                fs = float(pdfium_c.FPDFText_GetFontSize(tp_raw, ci))
                if fs < 1.0:
                    if oid:
                        obj_hidden_cache[oid] = "tiny_font"
                    return "tiny_font"

                rm = int(pdfium_c.FPDFTextObj_GetTextRenderMode(tobj)) if tobj else rm_unknown
                # 3. PDF Tr=3 (INVISIBLE) or Tr=7 (CLIP-only) render modes
                if rm in rm_invisible:
                    if oid:
                        obj_hidden_cache[oid] = "invisible_render_mode"
                    return "invisible_render_mode"

                fr, fg, fb, fa = (
                    ctypes.c_uint(),
                    ctypes.c_uint(),
                    ctypes.c_uint(),
                    ctypes.c_uint(),
                )
                ok_fill = bool(
                    pdfium_c.FPDFText_GetFillColor(
                        tp_raw,
                        ci,
                        ctypes.byref(fr),
                        ctypes.byref(fg),
                        ctypes.byref(fb),
                        ctypes.byref(fa),
                    )
                )
                fill_rgba = (fr.value, fg.value, fb.value, fa.value) if ok_fill else None
                stroke_rgba: tuple[int, int, int, int] | None = None
                if rm in rm_needs_stroke:
                    sr, sg, sb, sa = (
                        ctypes.c_uint(),
                        ctypes.c_uint(),
                        ctypes.c_uint(),
                        ctypes.c_uint(),
                    )
                    if pdfium_c.FPDFText_GetStrokeColor(
                        tp_raw,
                        ci,
                        ctypes.byref(sr),
                        ctypes.byref(sg),
                        ctypes.byref(sb),
                        ctypes.byref(sa),
                    ):
                        stroke_rgba = (sr.value, sg.value, sb.value, sa.value)
                style = (fs, rm, fill_rgba, stroke_rgba)
                if oid:
                    obj_style_cache[oid] = style
                    first_res = _eval_color_hidden(rm, fill_rgba, stroke_rgba, bg_palette[0])
                    if len(bg_palette) == 1 or all(
                        _eval_color_hidden(rm, fill_rgba, stroke_rgba, bg) == first_res
                        for bg in bg_palette[1:]
                    ):
                        obj_hidden_cache[oid] = first_res
                        return first_res

            fs, rm, fill_rgba, stroke_rgba = style
            if fs < 1.0:
                return "tiny_font"
            if rm in rm_invisible:
                return "invisible_render_mode"

            # 4. White-on-white / background-matched color check (respecting dark banners)
            char_cx_pdf = (left + right) / 2.0
            char_cy_pdf = (bottom + top) / 2.0
            bg_rgb = _bg_rgb_at(char_cx_pdf, char_cy_pdf, bg_paths) if bg_paths else (255, 255, 255)
            return _eval_color_hidden(rm, fill_rgba, stroke_rgba, bg_rgb)
        except Exception:  # noqa: BLE001
            return None

    col_gap_thresh = max(10.0, 0.02 * width_pt)
    runs: list[_TextBox] = []
    hidden_audit: list[dict[str, Any]] = []
    visible_raw_chars: list[str] = []
    zw_stripped_count = 0

    cur_hidden_reason: str | None = None
    cur_hidden_chars: list[str] = []

    def flush_hidden() -> None:
        nonlocal cur_hidden_reason, cur_hidden_chars
        if cur_hidden_reason and cur_hidden_chars:
            raw_excerpt = "".join(cur_hidden_chars).strip()
            if raw_excerpt:
                hidden_audit.append(
                    {
                        "reason": cur_hidden_reason,
                        "char_count": len(_WS_COLLAPSE_RE.sub("", raw_excerpt)),
                        "excerpt": raw_excerpt[:160],
                    }
                )
        cur_hidden_reason = None
        cur_hidden_chars = []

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
        # 5. Stealth zero-width Unicode chars (stripped silently without fracturing visible words)
        if ch in _STEALTH_ZERO_WIDTH_CHARS:
            zw_stripped_count += 1
            continue
        if ch in "\r\n":
            flush_hidden()
            flush_run()
            visible_raw_chars.append(ch)
            continue
        if ch in _SOFT_EOL_MARKERS:
            flush_hidden()
            if run_chars:
                run_chars.append(ch)
                flush_run()
            visible_raw_chars.append(ch)
            continue
        if ch.isspace():
            if cur_hidden_reason is not None:
                cur_hidden_chars.append(" ")
            elif run_chars:
                pending_space = True
            visible_raw_chars.append(ch)
            continue

        left, bottom, right, top = get_charbox_fn(ci)
        left_f, bottom_f, right_f, top_f = float(left), float(bottom), float(right), float(top)
        hidden_reason = _char_hidden_reason(ci, left_f, bottom_f, right_f, top_f)
        if hidden_reason is not None:
            if cur_hidden_reason != hidden_reason:
                flush_hidden()
                cur_hidden_reason = hidden_reason
            cur_hidden_chars.append(ch)
            continue

        flush_hidden()
        visible_raw_chars.append(ch)

        cx0 = left_f
        cx1 = right_f
        ctop = max(0.0, height_pt - top_f)
        cbot = max(ctop, height_pt - bottom_f)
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

    flush_hidden()
    flush_run()
    if zw_stripped_count > 0:
        hidden_audit.append(
            {
                "reason": "stealth_zero_width_chars",
                "char_count": zw_stripped_count,
                "excerpt": f"{zw_stripped_count} stealth zero-width Unicode char(s) stripped",
            }
        )
    return runs, hidden_audit, "".join(visible_raw_chars)


def _extract_pdfium_boxes(
    textpage: Any,
    width_pt: float,
    height_pt: float,
    *,
    raw_text: str | None = None,
    crop_box: tuple[float, float, float, float] | None = None,
    filled_paths: list[tuple[float, float, float, float, int, int, int, int]] | None = None,
) -> tuple[list[_TextBox], list[dict[str, Any]], list[dict[str, Any]], str]:
    """Extract top-down visible ``_TextBox`` items, margin audit, hidden audit, and visible text."""
    raw_boxes, hidden_audit, visible_raw = _extract_pdfium_char_runs(
        textpage,
        width_pt,
        height_pt,
        raw_text=raw_text,
        crop_box=crop_box,
        filled_paths=filled_paths,
    )
    if raw_boxes is None:
        raw_boxes = []
        clip_l, clip_b, clip_r, clip_t = crop_box or (0.0, 0.0, width_pt, height_pt)
        n_rects = textpage.count_rects()
        for idx in range(n_rects):
            left, bottom, right, top = textpage.get_rect(idx)
            if (
                float(right) <= clip_l
                or float(left) >= clip_r
                or float(top) <= clip_b
                or float(bottom) >= clip_t
            ):
                continue
            raw = textpage.get_text_bounded(left, bottom, right, top) or ""
            zw_found = len(_STEALTH_ZERO_WIDTH_RE.findall(raw))
            if zw_found:
                raw = _STEALTH_ZERO_WIDTH_RE.sub("", raw)
                hidden_audit.append(
                    {
                        "reason": "stealth_zero_width_chars",
                        "char_count": zw_found,
                        "excerpt": f"{zw_found} stealth zero-width Unicode char(s) stripped",
                    }
                )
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

    return boxes, stripped_margin, hidden_audit, visible_raw


def _inline_merge_max_gap(boxes: list[_TextBox], page_width: float) -> float:
    """Compute font-scaled horizontal merge cap preventing accidental cross-gutter column fusion."""
    heights = [b.height for b in boxes if b.height >= 3.0]
    median_h = statistics.median(heights) if heights else 10.0
    scaled = max(1.5 * median_h, 12.0)
    if page_width > 0.0:
        return min(scaled, max(12.0, 0.03 * page_width))
    return scaled


def _merge_inline_boxes(
    boxes: list[_TextBox], *, max_gap: float | None = None
) -> list[_TextBox]:
    """O(N log B) Y-sweep band clustering, left-to-right x0 sort, overlap dedup, and merge.

    Prevents TrueType Turkish diacritics (``ğ, ı, ş, İ``) and shifted Word/DergiPark hyphens
    (``-``, ``–``, ``—``, ``,``) from tearing onto standalone lines, deduplicates overlapping
    char reads, and applies proportional word-space thresholds (``gap > 0.28 * median_h``).
    """
    if not boxes:
        return []

    # 1. Cluster into horizontal line bands via sorted Y-sweep window (bisect on band_cys).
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
    band_cys: list[float] = []
    # Each entry: [top, bottom, cy, height, has_non_narrow]
    band_stats: list[list[Any]] = []
    max_band_h = 8.0

    for box in by_cy:
        b_cy = (box.top + box.bottom) / 2.0
        is_narrow = _is_narrow_punct_box(box) or box.height < 3.0
        search_rad = max(max_band_h, box.height, 8.0) * 1.5
        lo = bisect.bisect_left(band_cys, b_cy - search_rad)
        hi = bisect.bisect_right(band_cys, b_cy + search_rad)

        best_idx: int | None = None
        best_dist = float("inf")
        for idx in range(lo, hi):
            st = band_stats[idx]
            b_top: float = st[0]
            b_bot: float = st[1]
            band_cy: float = st[2]
            band_h: float = st[3]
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
                in_band = y_overlap >= 0.45 * min_h or cy_dist <= 0.40 * eff_band_h
            if in_band and cy_dist < best_dist:
                best_dist = cy_dist
                best_idx = idx

        if best_idx is None:
            ins = bisect.bisect_left(band_cys, b_cy)
            bh = max(box.height, 1.0)
            band_cys.insert(ins, b_cy)
            bands.insert(ins, [box])
            band_stats.insert(ins, [box.top, box.bottom, b_cy, bh, not is_narrow])
            if bh > max_band_h:
                max_band_h = bh
        else:
            bands[best_idx].append(box)
            if not is_narrow:
                st = band_stats[best_idx]
                if not st[4]:
                    st[0], st[1], st[4] = box.top, box.bottom, True
                else:
                    if box.top < st[0]:
                        st[0] = box.top
                    if box.bottom > st[1]:
                        st[1] = box.bottom
                new_cy = (st[0] + st[1]) / 2.0
                new_h = max(st[1] - st[0], 1.0)
                st[2], st[3] = new_cy, new_h
                band_cys[best_idx] = new_cy
                # Maintain strict sorted invariant on band_cys via O(1) local bubble if cy shifted.
                cur_i = best_idx
                while cur_i > 0 and band_cys[cur_i] < band_cys[cur_i - 1]:
                    band_cys[cur_i], band_cys[cur_i - 1] = band_cys[cur_i - 1], band_cys[cur_i]
                    bands[cur_i], bands[cur_i - 1] = bands[cur_i - 1], bands[cur_i]
                    band_stats[cur_i], band_stats[cur_i - 1] = (
                        band_stats[cur_i - 1],
                        band_stats[cur_i],
                    )
                    cur_i -= 1
                while cur_i + 1 < len(band_cys) and band_cys[cur_i] > band_cys[cur_i + 1]:
                    band_cys[cur_i], band_cys[cur_i + 1] = band_cys[cur_i + 1], band_cys[cur_i]
                    bands[cur_i], bands[cur_i + 1] = bands[cur_i + 1], bands[cur_i]
                    band_stats[cur_i], band_stats[cur_i + 1] = (
                        band_stats[cur_i + 1],
                        band_stats[cur_i],
                    )
                    cur_i += 1
                if new_h > max_band_h:
                    max_band_h = new_h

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


def _split_centered_heading_ycut(
    boxes: list[_TextBox],
    page_width: float,
) -> tuple[list[_TextBox], list[_TextBox]] | None:
    """Detect a horizontal Y-cut separating top narrow centered headings from a multi-column body.

    Triggers strictly when:
    1. A clean vertical gap separates a top prefix band from a lower body band (>= 4 boxes).
    2. Every box in the top prefix band is horizontally centered near ``page_width / 2``
       (``|cx - page_width / 2| <= 0.10 * page_width``) with no side-by-side column pairs.
    3. The lower body band exposes valid vertical X-gutters via ``_find_x_gutters()``.
    """
    if len(boxes) < 6 or page_width <= 0:
        return None
    sorted_y = sorted(boxes, key=lambda b: (b.top, b.x0))
    heights = [b.height for b in sorted_y if b.height >= 3.0]
    median_h = statistics.median(heights) if heights else 10.0
    min_y_gap = max(0.8 * median_h, 4.0)
    page_cx = page_width / 2.0

    # Build horizontal Y-bands (boxes overlapping vertically belong to one band)
    y_bands: list[tuple[float, float, list[_TextBox]]] = []
    for box in sorted_y:
        if not y_bands:
            y_bands.append((box.top, box.bottom, [box]))
            continue
        prev_top, prev_bot, prev_items = y_bands[-1]
        if box.top < prev_bot + 1.0:
            y_bands[-1] = (min(prev_top, box.top), max(prev_bot, box.bottom), [*prev_items, box])
        else:
            y_bands.append((box.top, box.bottom, [box]))

    if len(y_bands) < 3:
        return None

    prefix_boxes: list[_TextBox] = []
    for b_idx in range(len(y_bands) - 1):
        _, cur_bot, cur_items = y_bands[b_idx]
        # Every band in the top centered-heading prefix must be a single centered narrow line
        if len(cur_items) != 1:
            break
        only = cur_items[0]
        box_cx = (only.x0 + only.x1) / 2.0
        if abs(box_cx - page_cx) > 0.10 * page_width:
            break
        prefix_boxes.append(only)
        next_top = y_bands[b_idx + 1][0]
        if next_top - cur_bot >= min_y_gap:
            lower_boxes = [item for _, _, items in y_bands[b_idx + 1 :] for item in items]
            if len(lower_boxes) >= 4:
                l_left = min(b.x0 for b in lower_boxes)
                l_right = max(b.x1 for b in lower_boxes)
                if _find_x_gutters(lower_boxes, l_left, l_right, page_width):
                    return prefix_boxes, lower_boxes
    return None


def _merge_region_bboxes(
    regions: list[tuple[float, float, float, float]],
    *,
    pad: float = 4.0,
) -> list[tuple[float, float, float, float]]:
    """Merge overlapping or tightly adjacent top-down bounding boxes ``(x0, top, x1, bottom)``."""
    valid = [
        (min(r[0], r[2]), min(r[1], r[3]), max(r[0], r[2]), max(r[1], r[3]))
        for r in regions
        if r[2] > r[0] and r[3] > r[1]
    ]
    if not valid:
        return []
    valid.sort(key=lambda r: (r[1], r[0]))
    merged: list[tuple[float, float, float, float]] = [valid[0]]
    for rx0, rtop, rx1, rbot in valid[1:]:
        changed = False
        for idx, (mx0, mtop, mx1, mbot) in enumerate(merged):
            if (
                rx0 <= mx1 + pad
                and rx1 >= mx0 - pad
                and rtop <= mbot + pad
                and rbot >= mtop - pad
            ):
                merged[idx] = (min(mx0, rx0), min(mtop, rtop), max(mx1, rx1), max(mbot, rbot))
                changed = True
                break
        if not changed:
            merged.append((rx0, rtop, rx1, rbot))
    merged.sort(key=lambda r: (r[1], r[0]))
    return merged


def _collect_page_masked_regions(
    page_tables: list[ExtractedTable],
    h_rules_td: list[tuple[float, float, float, float]],
    figure_boxes_td: list[tuple[float, float, float, float]],
    width_pt: float,
    height_pt: float,
    *,
    caption_ys: list[float] | None = None,
) -> list[tuple[float, float, float, float]]:
    """Collect wide table and figure bounding boxes on a page for XY-Cut++ pre-masking."""
    if width_pt <= 0.0:
        return []
    raw_regions: list[tuple[float, float, float, float]] = []

    for tbl in page_tables:
        if tbl.bbox is not None and len(tbl.bbox) == 4:
            raw_regions.append(
                (float(tbl.bbox[0]), float(tbl.bbox[1]), float(tbl.bbox[2]), float(tbl.bbox[3]))
            )

    if h_rules_td:
        wide_rules = [
            r for r in _dedup_horizontal_rules(h_rules_td) if (r[2] - r[0]) >= 0.35 * width_pt
        ]
        if len(wide_rules) >= 2:
            for cluster in _cluster_booktabs_envelopes(
                wide_rules, width_pt, caption_ys=caption_ys
            ):
                ex0 = max(0.0, min(r[0] for r in cluster) - 4.0)
                etop = max(0.0, min(r[1] for r in cluster) - 2.0)
                ex1 = min(width_pt, max(r[2] for r in cluster) + 4.0)
                ebot = min(height_pt, max(r[3] for r in cluster) + 2.0) if height_pt > 0 else (
                    max(r[3] for r in cluster) + 2.0
                )
                if ex1 > ex0 + 10.0 and ebot > etop + 10.0:
                    raw_regions.append((ex0, etop, ex1, ebot))

    raw_regions.extend(figure_boxes_td)

    wide_filtered: list[tuple[float, float, float, float]] = []
    for rx0, rtop, rx1, rbot in raw_regions:
        rw = rx1 - rx0
        rh = rbot - rtop
        if rw <= 0.0 or rh <= 0.0:
            continue
        if height_pt > 0.0 and rw >= 0.92 * width_pt and rh >= 0.80 * height_pt:
            continue
        if rw >= 0.50 * width_pt or (rx0 < 0.42 * width_pt and rx1 > 0.58 * width_pt):
            wide_filtered.append((rx0, rtop, rx1, rbot))
    return _merge_region_bboxes(wide_filtered)


def _xycut_order_with_status(
    boxes: list[_TextBox],
    page_width: float,
    *,
    depth: int = 0,
    masked_regions: list[tuple[float, float, float, float]] | None = None,
) -> tuple[list[_TextBox], bool]:
    """Geometric XY-Cut++ ordering with wide table/figure pre-masking & box conservation."""
    inline_gap = _inline_merge_max_gap(boxes, page_width)
    if len(boxes) <= 1 or depth >= 6:
        return _merge_inline_boxes(boxes, max_gap=inline_gap), False

    band_left = min(b.x0 for b in boxes)
    band_right = max(b.x1 for b in boxes)
    band_width = max(band_right - band_left, 1.0)

    # Pre-masking Stage A: isolate detected wide table/figure bboxes BEFORE X-cut column
    # splitting so multi-column tables/figures neither collapse the central X-gutter nor get
    # sliced vertically into left/right halves. Every captured box stays conserved in row order.
    captured_indices: set[int] = set()
    masked_barriers: list[tuple[float, float, float, float, list[_TextBox]]] = []
    if masked_regions and page_width > 0.0:
        wide_regs = _merge_region_bboxes(
            [
                (rx0, rtop, rx1, rbot)
                for rx0, rtop, rx1, rbot in masked_regions
                if rbot > rtop
                and (
                    (rx1 - rx0) >= 0.50 * page_width
                    or (rx0 < 0.42 * page_width and rx1 > 0.58 * page_width)
                )
            ]
        )
        for rx0, rtop, rx1, rbot in wide_regs:
            reg_idxs: list[int] = []
            for bi, b in enumerate(boxes):
                if bi in captured_indices:
                    continue
                b_cx = (b.x0 + b.x1) / 2.0
                b_cy = (b.top + b.bottom) / 2.0
                if (rx0 - 4.0) <= b_cx <= (rx1 + 4.0) and (rtop - 3.0) <= b_cy <= (rbot + 3.0):
                    reg_idxs.append(bi)
            if not reg_idxs:
                continue

            # Attach a standalone table/figure caption directly above the masked region if no
            # prose box shares that vertical band (keeps caption glued to its wide table/figure).
            eff_top = rtop
            for bi, b in enumerate(boxes):
                if bi in captured_indices or bi in reg_idxs:
                    continue
                v_gap = eff_top - b.bottom
                if not (0.0 <= v_gap <= 22.0):
                    continue
                if min(b.x1, rx1 + 10.0) - max(b.x0, rx0 - 10.0) <= 0.0:
                    continue
                txt_strip = b.text.strip()
                if not (
                    _CAPTION_LINE_RE.match(txt_strip)
                    or _CAPTION_CONT_ONLY_RE.match(txt_strip)
                    or _CAPTION_HEADER_ONLY_RE.match(txt_strip)
                ):
                    continue
                has_beside_prose = any(
                    oi != bi
                    and oi not in captured_indices
                    and oi not in reg_idxs
                    and min(ob.bottom, b.bottom + 1.0) > max(ob.top, b.top - 1.0)
                    for oi, ob in enumerate(boxes)
                )
                if not has_beside_prose:
                    reg_idxs.append(bi)
                    eff_top = min(eff_top, b.top)

            captured_indices.update(reg_idxs)
            reg_boxes = [boxes[bi] for bi in reg_idxs]
            ordered_reg = _merge_inline_boxes(reg_boxes, max_gap=None)
            masked_barriers.append(
                (
                    min(rx0, min(b.x0 for b in ordered_reg)),
                    min(eff_top, min(b.top for b in ordered_reg)),
                    max(rx1, max(b.x1 for b in ordered_reg)),
                    max(rbot, max(b.bottom for b in ordered_reg)),
                    ordered_reg,
                )
            )

    # Pre-masking Stage B: separate full-width spanning elements (titles, abstracts, wide eqs)
    # that would otherwise bridge the column gutters, while STRICTLY conserving every non-spanning
    # box (above, beside [top <= y_c < bottom], and below — zero silent drops, R23-008).
    span_thresh = 0.58 * page_width
    unmasked = [b for bi, b in enumerate(boxes) if bi not in captured_indices]
    spanning = [b for b in unmasked if b.width >= span_thresh]
    non_spanning = [b for b in unmasked if b.width < span_thresh]

    all_barriers: list[tuple[float, float, float, float, list[_TextBox]]] = [
        *masked_barriers,
        *((sp.x0, sp.top, sp.x1, sp.bottom, [sp]) for sp in spanning),
    ]

    if all_barriers and (non_spanning or masked_barriers):
        all_barriers.sort(key=lambda item: (item[1], item[0]))
        ordered_out: list[_TextBox] = []
        any_xcut = False
        assigned: set[int] = set()
        for bx0, btop, _bx1, bbot, b_group in all_barriers:
            above: list[_TextBox] = []
            beside: list[_TextBox] = []
            for bi, b in enumerate(non_spanning):
                if bi in assigned:
                    continue
                b_cy = (b.top + b.bottom) / 2.0
                if b_cy < btop:
                    above.append(b)
                    assigned.add(bi)
                elif b_cy < bbot:
                    beside.append(b)
                    assigned.add(bi)
            if above:
                sub_ord, sub_cut = _xycut_order_with_status(above, page_width, depth=depth + 1)
                ordered_out.extend(sub_ord)
                any_xcut = any_xcut or sub_cut
            if beside:
                left_beside = [b for b in beside if (b.x0 + b.x1) / 2.0 < bx0]
                right_beside = [b for b in beside if (b.x0 + b.x1) / 2.0 >= bx0]
                if left_beside:
                    ordered_out.extend(_merge_inline_boxes(left_beside, max_gap=inline_gap))
                ordered_out.extend(b_group)
                if right_beside:
                    ordered_out.extend(_merge_inline_boxes(right_beside, max_gap=inline_gap))
            else:
                ordered_out.extend(b_group)
        below = [b for bi, b in enumerate(non_spanning) if bi not in assigned]
        if below:
            sub_ord, sub_cut = _xycut_order_with_status(below, page_width, depth=depth + 1)
            ordered_out.extend(sub_ord)
            any_xcut = any_xcut or sub_cut
        return ordered_out, any_xcut

    # Try narrow centered heading horizontal Y-cut BEFORE X-cuts so a narrow centered
    # title/author block above a 2-column body is never split as a middle column (R23-008).
    if band_width >= 0.40 * page_width:
        y_split = _split_centered_heading_ycut(boxes, page_width)
        if y_split is not None:
            top_headings, lower_body = y_split
            top_ord = _merge_inline_boxes(top_headings, max_gap=inline_gap)
            body_ord, body_cut = _xycut_order_with_status(
                lower_body, page_width, depth=depth + 1
            )
            return [*top_ord, *body_ord], body_cut

        # Try X-cuts (central 20%-80% gutter window)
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

    return _merge_inline_boxes(boxes, max_gap=inline_gap), False


def _normalize_boilerplate_template(text: str) -> str:
    """Normalize a header/footer candidate so varying page numbers match across pages."""
    cleaned = _DIGITS_RUN_RE.sub("#", text.strip())
    cleaned = _WS_COLLAPSE_RE.sub(" ", cleaned)
    return fold_tr(cleaned, ascii_fold=False)


def _is_heading_like(text: str) -> bool:
    """Return True if a line looks like a real section heading (never strip as boilerplate)."""
    stripped = text.strip()
    if (
        _NUMBERED_HEADING_RE.match(stripped)
        or _ROMAN_HEADING_RE.match(stripped)
        or _APPENDIX_HEADING_RE.match(stripped)
    ):
        return True
    if fold_tr(stripped.rstrip(":"), ascii_fold=False) in _IMRAD_UNNUMBERED_HEADINGS:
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


# ---------------------------------------------------------------------------
# Hybrid Section Detection (Numbered + TR/EN IMRaD + Typographic)
# ---------------------------------------------------------------------------


def _extract_heading_core_folded(stripped: str) -> str:
    """Strip optional leading numeric/roman prefix and trailing colon, returning TR-folded text."""
    s = stripped.strip().rstrip(":").strip()
    m = _NUMBERED_HEADING_RE.match(s)
    if m:
        s = m.group(2).strip()
    else:
        rm = _ROMAN_HEADING_RE.match(s)
        if rm:
            s = rm.group(2).strip()
    return fold_tr(s, ascii_fold=False)


def _detect_page_sections(
    page_no: int,
    page_text: str,
    page_offset: int,
    *,
    line_spans: list[list[float | int]] | None = None,
    median_line_height: float | None = None,
    single_line_heights: dict[int, float] | None = None,
    eol_merged_offsets: set[int] | None = None,
    in_references_state: list[bool] | None = None,
    ref_lines_out: list[tuple[int, str]] | None = None,
) -> list[DocumentSection]:
    """Detect numbered (dotted & dotless), TR/EN IMRaD, Appendix, and typographic headings.

    Stops creating fake sections inside ``References`` / ``Kaynakça`` blocks until an explicit
    ``Appendix`` / ``Ekler`` heading is encountered (R23-036). When ``ref_lines_out`` is given,
    collects bounded bibliography lines emitted while ``in_references_state[0]`` is active.
    """
    sections: list[DocumentSection] = []
    ref_state = in_references_state if in_references_state is not None else [False]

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
        was_in_refs = ref_state[0]
        matched_heading = False
        if (
            pos not in merged_offsets
            and stripped
            and len(stripped) <= 95
            and "http" not in stripped.lower()
        ):
            folded_no_colon = fold_tr(stripped.rstrip(":").strip(), ascii_fold=False)
            ends_with_colon = stripped.endswith(":")
            allow_colon = ends_with_colon and (
                folded_no_colon in _IMRAD_UNNUMBERED_HEADINGS
                or bool(_APPENDIX_HEADING_RE.match(stripped.rstrip(":").strip()))
            )
            bad_trailing = stripped.endswith((".", ",", ";")) or (
                ends_with_colon and not allow_colon
            )

            if not bad_trailing:
                words = stripped.split()
                matched_id: str | None = None
                matched_level: int | None = None

                # Inside References/Kaynakça: ONLY explicit Appendix / Ekler headings may reopen
                # sectioning — never promote numbered bibliography entries ("1. Smith et al. ...").
                if ref_state[0]:
                    am = _APPENDIX_HEADING_RE.match(stripped.rstrip(":").strip())
                    if am:
                        slug = _NON_ALNUM_SLUG_RE.sub(
                            "-", fold_tr(stripped, ascii_fold=True)
                        ).strip("-")
                        matched_id = f"sec-{slug[:32] or 'appendix'}"
                        matched_level = 1
                        ref_state[0] = False
                    elif len(words) <= 4 and folded_no_colon in _APPENDIX_HEADINGS:
                        slug = _NON_ALNUM_SLUG_RE.sub(
                            "-", fold_tr(folded_no_colon, ascii_fold=True)
                        ).strip("-")
                        matched_id = f"sec-{slug or 'appendix'}"
                        matched_level = 1
                        ref_state[0] = False
                else:
                    # 1. Numbered heading (Arabic, dotted OR dotless): "1. Intro", "1 Introduction"
                    m = _NUMBERED_HEADING_RE.match(stripped)
                    if m:
                        raw_prefix = m.group(1)
                        prefix = raw_prefix.rstrip(".")
                        first_num = int(prefix.split(".")[0])
                        body_words = m.group(2).split()
                        is_dotless_single = "." not in raw_prefix
                        valid_num = 1 <= first_num <= 25 and len(body_words) <= 12
                        if valid_num and is_dotless_single:
                            first_body_word = fold_tr(
                                _NON_TR_ALPHA_RE.sub("", body_words[0]),
                                ascii_fold=False,
                            )
                            if len(body_words) > 8 or first_body_word in _DOTLESS_COUNT_NOUNS:
                                valid_num = False
                        if valid_num:
                            matched_id = f"sec-{prefix}"
                            matched_level = min(prefix.count(".") + 1, 6)

                    # 2. Roman-numeral heading: "I. Introduction", "II. Related Work"
                    if matched_level is None:
                        rm = _ROMAN_HEADING_RE.match(stripped)
                        if rm and len(rm.group(2).split()) <= 12:
                            matched_id = f"sec-{rm.group(1).lower()}"
                            matched_level = 1

                    # 3. Explicit Appendix heading ("APPENDIX A", "Appendix B: Proofs", "Ek 1")
                    if matched_level is None:
                        am = _APPENDIX_HEADING_RE.match(stripped.rstrip(":").strip())
                        if am and len(words) <= 10:
                            slug = _NON_ALNUM_SLUG_RE.sub(
                                "-", fold_tr(stripped, ascii_fold=True)
                            ).strip("-")
                            matched_id = f"sec-{slug[:32] or 'appendix'}"
                            matched_level = 1

                    # 4. Unnumbered TR/EN IMRaD heading
                    if matched_level is None and len(words) <= 6:
                        if folded_no_colon in _IMRAD_UNNUMBERED_HEADINGS:
                            slug = _NON_ALNUM_SLUG_RE.sub(
                                "-", fold_tr(folded_no_colon, ascii_fold=True)
                            ).strip("-")
                            matched_id = f"sec-{slug or 'imrad'}"
                            matched_level = 1

                    # 5. Typographic heading (noticeably taller font than body median)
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
                            slug = _NON_ALNUM_SLUG_RE.sub(
                                "-", fold_tr(stripped, ascii_fold=True)
                            ).strip("-")
                            matched_id = f"sec-typo-{slug[:24] or page_no}"
                            matched_level = 1

                if matched_level is not None:
                    matched_heading = True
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
                    core_folded = _extract_heading_core_folded(stripped)
                    if core_folded in _REFERENCES_HEADINGS:
                        ref_state[0] = True
        if (
            ref_lines_out is not None
            and was_in_refs
            and ref_state[0]
            and not matched_heading
            and stripped
            and len(ref_lines_out) < _MAX_PDF_REF_LINES
        ):
            ref_lines_out.append((page_no, stripped))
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


def _clean_doi_token(raw_doi: str) -> str:
    """Strip trailing sentence punctuation from a matched DOI while preserving balanced parens."""
    doi = raw_doi.strip()
    while doi and doi[-1] in ".,;:'\"\u00bb\u201d":
        doi = doi[:-1]
    while doi.endswith(")") and doi.count(")") > doi.count("("):
        doi = doi[:-1]
    while doi and doi[-1] in ".,;:":
        doi = doi[:-1]
    return doi


def _join_ref_entry_lines(lines: list[str]) -> str:
    """Join wrapped bibliography lines without breaking wrapped DOIs or arXiv IDs."""
    if not lines:
        return ""
    out = lines[0]
    for nxt in lines[1:]:
        tail = out[-55:].lower()
        if out.endswith(("/", "-")) and ("10." in tail or "doi" in tail or "arxiv" in tail):
            out = out + nxt
        else:
            out = f"{out} {nxt}"
    return _WS_COLLAPSE_RE.sub(" ", out).strip()


def _extract_pdf_references(ref_lines: list[tuple[int, str]]) -> list[dict[str, Any]]:
    """Parse bounded structured bibliography records (DOI, arXiv ID, year) from PDF ref lines."""
    if not ref_lines:
        return []
    bounded = ref_lines[:_MAX_PDF_REF_LINES]
    grouped: list[tuple[int, str | None, list[str]]] = []

    cur_page = 0
    cur_label: str | None = None
    cur_lines: list[str] = []
    cur_chars = 0

    def _flush() -> None:
        nonlocal cur_page, cur_label, cur_lines, cur_chars
        if cur_lines:
            grouped.append((cur_page, cur_label, cur_lines))
        cur_page = 0
        cur_label = None
        cur_lines = []
        cur_chars = 0

    for page_no, line in bounded:
        m_num = _PDF_REF_NUM_START_RE.match(line)
        if m_num is not None:
            _flush()
            cur_page = page_no
            cur_label = m_num.group("bnum") or m_num.group("dnum")
            cur_lines = [line]
            cur_chars = len(line)
            continue

        if not cur_lines:
            cur_page = page_no
            cur_label = None
            cur_lines = [line]
            cur_chars = len(line)
            continue

        hit_cap = (
            len(cur_lines) >= _MAX_PDF_REF_ENTRY_LINES
            or cur_chars + len(line) >= _MAX_PDF_REF_RAW_CHARS
        )
        start_unnumbered = False
        if cur_label is None and not hit_cap:
            if _PDF_REF_AUTHOR_START_RE.match(line) or _PDF_REF_INST_START_RE.match(line):
                cur_text = " ".join(cur_lines)
                has_signal = (
                    _PDF_REF_PAREN_YEAR_RE.search(cur_text) is not None
                    or _PDF_REF_YEAR_RE.search(cur_text) is not None
                    or _PDF_REF_DOI_RE.search(cur_text) is not None
                    or _PDF_REF_ARXIV_RE.search(cur_text) is not None
                )
                if has_signal:
                    start_unnumbered = True

        if hit_cap or start_unnumbered:
            _flush()
            cur_page = page_no
            cur_label = None
            cur_lines = [line]
            cur_chars = len(line)
        else:
            cur_lines.append(line)
            cur_chars += len(line) + 1

    _flush()

    parsed: list[dict[str, Any]] = []
    for start_page, label, lines in grouped:
        if len(parsed) >= _MAX_PDF_PARSED_REFERENCES:
            break
        raw = _join_ref_entry_lines(lines)
        if len(raw) < 12:
            continue

        doi: str | None = None
        doi_span: tuple[int, int] | None = None
        dm = _PDF_REF_DOI_RE.search(raw)
        if dm is not None:
            cand_doi = _clean_doi_token(dm.group(1))
            if "/" in cand_doi and len(cand_doi) >= 7:
                doi = cand_doi
                doi_span = dm.span()

        arxiv_id: str | None = None
        arxiv_span: tuple[int, int] | None = None
        am = _PDF_REF_ARXIV_RE.search(raw)
        if am is not None:
            cand_ax = am.group(1).rstrip(".,;:")
            if cand_ax:
                arxiv_id = cand_ax
                arxiv_span = am.span()

        year_val: int | None = None
        pym = _PDF_REF_PAREN_YEAR_RE.search(raw)
        if pym is not None:
            y = int(pym.group(1))
            if 1800 <= y <= 2035:
                year_val = y
        if year_val is None:
            masked_raw = raw
            for sp in sorted(
                [s for s in (doi_span, arxiv_span) if s is not None], reverse=True
            ):
                masked_raw = masked_raw[: sp[0]] + " " + masked_raw[sp[1] :]
            ym = _PDF_REF_YEAR_RE.search(masked_raw)
            if ym is not None:
                y = int(ym.group(1))
                if 1800 <= y <= 2035:
                    year_val = y

        if doi is None and arxiv_id is None and year_val is None:
            continue

        first_author: str | None = None
        fam = _PDF_REF_FIRST_AUTHOR_RE.match(raw)
        if fam is not None:
            first_author = fam.group(1)

        parsed.append(
            {
                "ref_id": f"ref-{len(parsed) + 1}",
                "label": label,
                "year": year_val,
                "doi": doi,
                "arxiv_id": arxiv_id,
                "first_author": first_author,
                "page_no": start_page,
                "raw": raw[:_MAX_PDF_REF_RAW_CHARS],
            }
        )
    return parsed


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


# ---------------------------------------------------------------------------
# Geometric Footnote Detachment, Bilingual Captions & Two-Pass Booktabs Tables
# ---------------------------------------------------------------------------


def _dedup_horizontal_rules(
    rules: list[tuple[float, float, float, float]],
) -> list[tuple[float, float, float, float]]:
    """Merge duplicate/near-coincident horizontal rules (e.g. top/bottom edges of thin rects)."""
    if not rules:
        return []
    ordered = sorted(rules, key=lambda r: (r[1], r[0]))
    merged: list[tuple[float, float, float, float]] = [ordered[0]]
    for x0, top, x1, bot in ordered[1:]:
        px0, ptop, px1, pbot = merged[-1]
        if abs(top - ptop) <= 2.5 and abs(x0 - px0) <= 8.0 and abs(x1 - px1) <= 8.0:
            merged[-1] = (min(px0, x0), min(ptop, top), max(px1, x1), max(pbot, bot))
        else:
            merged.append((x0, top, x1, bot))
    return merged


def _select_footnote_separator_rules(
    h_rules_td: list[tuple[float, float, float, float]],
    width_pt: float,
    height_pt: float,
) -> list[tuple[float, float, float, float]]:
    """Return lower-page horizontal rules that act as footnote separators (not table rules)."""
    if not h_rules_td or width_pt <= 0.0 or height_pt <= 0.0:
        return []
    deduped = _dedup_horizontal_rules(h_rules_td)
    separators: list[tuple[float, float, float, float]] = []
    for idx, (rx0, rtop, rx1, rbot) in enumerate(deduped):
        rw = rx1 - rx0
        if rtop < 0.70 * height_pt or rbot > 0.96 * height_pt:
            continue
        if rw < max(18.0, 0.05 * width_pt):
            continue
        # Exclude wide rules paired with another matching wide rule (booktabs table envelope).
        has_table_partner = False
        if rw >= 0.35 * width_pt:
            for jdx, (ox0, otop, ox1, _obot) in enumerate(deduped):
                if jdx == idx:
                    continue
                if (
                    abs(ox0 - rx0) <= max(18.0, 0.05 * width_pt)
                    and abs(ox1 - rx1) <= max(18.0, 0.05 * width_pt)
                    and abs(otop - rtop) >= 8.0
                ):
                    has_table_partner = True
                    break
        if has_table_partner:
            continue
        # Either a short/column separator rule (<= 60% width) or a lone rule in bottom 22%.
        if rw <= 0.60 * width_pt or rtop >= 0.78 * height_pt:
            separators.append((rx0, rtop, rx1, rbot))
    return separators


def _extract_page_footnotes(
    boxes: list[_TextBox],
    width_pt: float,
    height_pt: float,
    *,
    h_rules_td: list[tuple[float, float, float, float]],
    doc_median_h: float | None = None,
    compound_lexicon: frozenset[str] | None = None,
) -> tuple[list[_TextBox], list[str], int]:
    """Detach bottom-band geometric footnotes before XY-Cut++ to protect body reading order.

    A box is classified as a footnote when either:
    1. It sits directly below a detected lower-page footnote separator rule, OR
    2. It sits in the bottom 20% band (``top >= 0.80 * height_pt``) with strictly smaller font
       height (``<= 0.88 * body_median_h``) and carries a footnote marker (or continues a
       detected footnote line immediately above it).
    """
    if not boxes or height_pt <= 0.0 or width_pt <= 0.0:
        return boxes, [], 0

    body_heights = [
        b.height
        for b in boxes
        if 0.08 * height_pt <= b.top < 0.80 * height_pt and b.height >= 3.0
    ]
    if body_heights:
        body_median_h = statistics.median(body_heights)
    elif doc_median_h is not None and doc_median_h > 0.0:
        body_median_h = doc_median_h
    else:
        all_h = [b.height for b in boxes if b.height >= 3.0]
        body_median_h = statistics.median(all_h) if all_h else 0.0

    sep_rules = _select_footnote_separator_rules(h_rules_td, width_pt, height_pt)
    bottom_band_y = 0.80 * height_pt
    mid_x = width_pt / 2.0

    # Evaluate boxes top-to-bottom so continuation lines below a footnote attach deterministically.
    indexed = sorted(enumerate(boxes), key=lambda pair: (pair[1].top, pair[1].x0))
    footnote_indices: set[int] = set()
    # Track last footnote box per column half (0=left/full, 1=right) for continuation lines.
    last_fn_by_col: dict[int, _TextBox] = {}

    for orig_idx, box in indexed:
        text = box.text.strip()
        if not text:
            continue
        if (
            _CAPTION_LINE_RE.match(text)
            or _CAPTION_CONT_ONLY_RE.match(text)
            or _CAPTION_HEADER_ONLY_RE.match(text)
        ):
            continue
        is_imrad_heading = fold_tr(text.rstrip(":").strip(), ascii_fold=False) in (
            _IMRAD_UNNUMBERED_HEADINGS
        )

        # 1. Footnote separator rule check
        below_rule = False
        for rx0, _rtop, rx1, rbot in sep_rules:
            rw = rx1 - rx0
            if box.top < rbot - 1.5:
                continue
            if body_median_h > 0.0 and box.height > 1.05 * body_median_h:
                continue
            full_width_rule = rw >= 0.55 * width_pt
            same_col_rule = (
                box.x0 >= rx0 - 15.0
                and (
                    box.x0 <= rx1 + 25.0
                    or ((rx0 < mid_x and box.x0 < mid_x) or (rx0 >= mid_x and box.x0 >= mid_x))
                )
            )
            if full_width_rule or same_col_rule:
                below_rule = True
                break

        if is_imrad_heading and not below_rule:
            continue

        # 2. Bottom-band smaller-font check (top >= 0.80 * page.height)
        is_small_bottom = (
            box.top >= bottom_band_y
            and body_median_h > 0.0
            and box.height <= 0.88 * body_median_h
        )
        col_key = 1 if (box.x0 >= mid_x - 10.0 and box.width < 0.55 * width_pt) else 0
        prev_fn = last_fn_by_col.get(col_key)
        continues_fn = (
            is_small_bottom
            and prev_fn is not None
            and 0.0 <= (box.top - prev_fn.bottom) <= max(1.6 * max(box.height, prev_fn.height), 8.0)
            and abs(box.x0 - prev_fn.x0) <= 35.0
        )

        if below_rule or (is_small_bottom and (_FOOTNOTE_MARKER_RE.match(text) or continues_fn)):
            footnote_indices.add(orig_idx)
            last_fn_by_col[col_key] = box

    if not footnote_indices:
        return boxes, [], 0

    kept_boxes = [b for i, b in enumerate(boxes) if i not in footnote_indices]
    raw_fn_boxes = [b for i, b in enumerate(boxes) if i in footnote_indices]
    footnote_non_ws = sum(len(_WS_COLLAPSE_RE.sub("", b.text)) for b in raw_fn_boxes)

    # Merge inline fragments within footnote lines (e.g. superscript number + footnote text).
    merged_fn = _merge_inline_boxes(raw_fn_boxes, max_gap=12.0)

    # Order footnotes left column then right column if 2-column footnotes exist, else top-down.
    left_fns = [b for b in merged_fn if (b.x0 + b.x1) / 2.0 < mid_x or b.width >= 0.55 * width_pt]
    right_fns = [b for b in merged_fn if b not in left_fns]
    if left_fns and right_fns and all(b.width < 0.55 * width_pt for b in left_fns):
        ordered_fn = sorted(left_fns, key=lambda b: (b.top, b.x0)) + sorted(
            right_fns, key=lambda b: (b.top, b.x0)
        )
    else:
        ordered_fn = sorted(merged_fn, key=lambda b: (b.top, b.x0))

    # Group multi-line footnotes into clean logical strings.
    grouped_lines: list[list[_TextBox]] = []
    for box in ordered_fn:
        if not grouped_lines:
            grouped_lines.append([box])
            continue
        prev = grouped_lines[-1][-1]
        same_col = abs(box.x0 - grouped_lines[-1][0].x0) <= 35.0
        v_gap = box.top - prev.bottom
        starts_new = (
            bool(_FOOTNOTE_MARKER_RE.match(box.text))
            or not same_col
            or v_gap < -2.0
            or v_gap > max(1.25 * max(prev.height, box.height), 7.0)
        )
        if starts_new:
            grouped_lines.append([box])
        else:
            grouped_lines[-1].append(box)

    footnotes: list[str] = []
    for group in grouped_lines:
        raw_joined = "\n".join(b.text.strip() for b in group if b.text.strip())
        cleaned, _ = normalize_pdf_text(
            raw_joined,
            fold_case=False,
            collapse_whitespace=True,
            preserve_hyphens=None,
            compound_lexicon=compound_lexicon,
        )
        if cleaned:
            footnotes.append(cleaned)

    return kept_boxes, footnotes, footnote_non_ws


def _classify_caption_kind(prefix: str) -> Literal["table", "figure"]:
    norm = fold_tr(prefix.rstrip("."), ascii_fold=False)
    return "table" if norm in _TABLE_CAPTION_PREFIXES else "figure"


def _extract_page_captions(
    boxes: list[_TextBox],
    *,
    page_no: int,
    page_text: str = "",
    compound_lexicon: frozenset[str] | None = None,
) -> list[dict[str, Any]]:
    """Extract structured bilingual Table/Figure captions without modifying body reading order."""
    captions: list[dict[str, Any]] = []
    if boxes:
        n = len(boxes)
        i = 0
        while i < n:
            box = boxes[i]
            cleaned_line = _clean_page_text_for_storage(
                box.text, compound_lexicon=compound_lexicon
            ).strip()
            m = _CAPTION_LINE_RE.match(cleaned_line)
            m_cont = None if m else _CAPTION_CONT_ONLY_RE.match(cleaned_line)
            header_only = (
                None if (m or m_cont) else _CAPTION_HEADER_ONLY_RE.match(cleaned_line)
            )

            if m is None and m_cont is None and header_only is None:
                i += 1
                continue

            cap_boxes = [box]
            cont_suffix = ""
            if m is not None:
                prefix = m.group("prefix")
                number = m.group("label")
                sep = m.group("sep")
                title_parts = [m.group("title").strip()]
            elif m_cont is not None:
                prefix = m_cont.group("prefix")
                number = m_cont.group("label")
                cont_suffix = _WS_COLLAPSE_RE.sub(" ", m_cont.group("cont")).strip()
                sep = m_cont.group("sep") or ""
                extra_title = (m_cont.group("title") or "").strip()
                title_parts = [extra_title] if extra_title else []
            else:
                if header_only is None:
                    raise RuntimeError("Unexpected empty caption header match.")
                # Standalone "Table 1" header requires an immediately following caption title line.
                if i + 1 >= n:
                    i += 1
                    continue
                nxt = boxes[i + 1]
                nxt_txt = _clean_page_text_for_storage(
                    nxt.text, compound_lexicon=compound_lexicon
                ).strip()
                v_gap = nxt.top - box.bottom
                if (
                    not nxt_txt
                    or _is_heading_like(nxt_txt)
                    or _CAPTION_LINE_RE.match(nxt_txt)
                    or _CAPTION_CONT_ONLY_RE.match(nxt_txt)
                    or _CAPTION_HEADER_ONLY_RE.match(nxt_txt)
                    or v_gap < -1.0
                    or v_gap > max(1.4 * max(box.height, nxt.height), 9.0)
                    or abs(nxt.x0 - box.x0) > 45.0
                ):
                    i += 1
                    continue
                prefix = header_only.group("prefix")
                number = header_only.group("label")
                sep = header_only.group("sep") or "."
                title_parts = [nxt_txt]
                cap_boxes.append(nxt)
                i += 1

            # Attach up to 2 tightly spaced wrapped continuation lines (avoiding prose/table bleed).
            cont_count = 0
            while i + 1 < n and cont_count < 2 and title_parts:
                prev_b = cap_boxes[-1]
                nxt_b = boxes[i + 1]
                nxt_clean = _clean_page_text_for_storage(
                    nxt_b.text, compound_lexicon=compound_lexicon
                ).strip()
                v_gap = nxt_b.top - prev_b.bottom
                if (
                    not nxt_clean
                    or _is_heading_like(nxt_clean)
                    or _CAPTION_LINE_RE.match(nxt_clean)
                    or _CAPTION_CONT_ONLY_RE.match(nxt_clean)
                    or _CAPTION_HEADER_ONLY_RE.match(nxt_clean)
                    or v_gap < -1.0
                    or v_gap > max(0.85 * max(prev_b.height, nxt_b.height), 5.5)
                    or abs(nxt_b.x0 - box.x0) > 45.0
                    or nxt_b.height > 1.15 * max(box.height, 4.0)
                ):
                    break
                # Stop if previous line already finished with sentence-ending period and gap grew.
                if title_parts[-1].endswith(".") and v_gap > max(0.55 * prev_b.height, 3.5):
                    break
                title_parts.append(nxt_clean)
                cap_boxes.append(nxt_b)
                cont_count += 1
                i += 1

            raw_title = "\n".join(title_parts)
            norm_title, _ = normalize_pdf_text(
                raw_title,
                fold_case=False,
                collapse_whitespace=True,
                preserve_hyphens=None,
                compound_lexicon=compound_lexicon,
            )
            label = f"{prefix} {number}"
            if cont_suffix:
                head = f"{label} {cont_suffix}"
                full_caption = f"{head}{sep} {norm_title}" if norm_title else head
                stored_title = norm_title or cont_suffix
            else:
                full_caption = f"{label}{sep} {norm_title}" if norm_title else label
                stored_title = norm_title
            bbox = [
                round(min(b.x0 for b in cap_boxes), 2),
                round(min(b.top for b in cap_boxes), 2),
                round(max(b.x1 for b in cap_boxes), 2),
                round(max(b.bottom for b in cap_boxes), 2),
            ]
            captions.append(
                {
                    "kind": _classify_caption_kind(prefix),
                    "label": label,
                    "number": number,
                    "title": stored_title,
                    "text": full_caption,
                    "page_no": page_no,
                    "bbox": bbox,
                }
            )
            i += 1
        return captions

    # Fallback line-based caption extraction when geometric boxes were unavailable.
    for raw_line in page_text.splitlines():
        stripped = raw_line.strip()
        m = _CAPTION_LINE_RE.match(stripped)
        if m is not None:
            prefix = m.group("prefix")
            number = m.group("label")
            sep = m.group("sep")
            title = _WS_COLLAPSE_RE.sub(" ", m.group("title")).strip()
            label = f"{prefix} {number}"
            captions.append(
                {
                    "kind": _classify_caption_kind(prefix),
                    "label": label,
                    "number": number,
                    "title": title,
                    "text": f"{label}{sep} {title}",
                    "page_no": page_no,
                    "bbox": None,
                }
            )
            continue
        m_cont = _CAPTION_CONT_ONLY_RE.match(stripped)
        if m_cont is not None:
            prefix = m_cont.group("prefix")
            number = m_cont.group("label")
            cont_suffix = _WS_COLLAPSE_RE.sub(" ", m_cont.group("cont")).strip()
            sep = m_cont.group("sep") or ""
            extra_title = _WS_COLLAPSE_RE.sub(" ", m_cont.group("title") or "").strip()
            label = f"{prefix} {number}"
            head = f"{label} {cont_suffix}"
            captions.append(
                {
                    "kind": _classify_caption_kind(prefix),
                    "label": label,
                    "number": number,
                    "title": extra_title or cont_suffix,
                    "text": f"{head}{sep} {extra_title}" if extra_title else head,
                    "page_no": page_no,
                    "bbox": None,
                }
            )
    return captions


def _prelim_table_caption_ys(boxes: list[_TextBox]) -> list[float]:
    """Return top Y-coordinates of candidate table caption boxes prior to XY-Cut++ ordering."""
    ys: list[float] = []
    for box in boxes:
        txt = box.text.strip()
        m = (
            _CAPTION_LINE_RE.match(txt)
            or _CAPTION_CONT_ONLY_RE.match(txt)
            or _CAPTION_HEADER_ONLY_RE.match(txt)
        )
        if m is not None and _classify_caption_kind(m.group("prefix")) == "table":
            ys.append(float(box.top))
    return ys


def _attach_table_captions(
    page_tables: list[ExtractedTable],
    page_captions: list[dict[str, Any]],
) -> None:
    """Associate extracted table captions with their closest ``ExtractedTable`` on the page."""
    if not page_tables or not page_captions:
        return
    table_caps = [cap for cap in page_captions if cap.get("kind") == "table"]
    if not table_caps:
        return

    used_cap_indices: set[int] = set()
    for tbl in page_tables:
        if tbl.caption:
            continue
        best_idx: int | None = None
        best_dist = float("inf")
        if tbl.bbox is not None:
            tx0, ttop, tx1, tbot = tbl.bbox
            for c_idx, cap in enumerate(table_caps):
                if c_idx in used_cap_indices:
                    continue
                cb = cap.get("bbox")
                if not (isinstance(cb, list) and len(cb) == 4):
                    continue
                cx0, ctop, cx1, cbot = (float(cb[0]), float(cb[1]), float(cb[2]), float(cb[3]))
                # Require horizontal overlap (or spanning caption above table).
                h_overlap = min(tx1, cx1) - max(tx0, cx0)
                if h_overlap < -20.0:
                    continue
                if cbot <= ttop + 8.0:
                    dist = max(0.0, ttop - cbot)
                    if dist <= 65.0 and dist < best_dist:
                        best_dist = dist
                        best_idx = c_idx
                elif ctop >= tbot - 8.0:
                    # Slightly prefer above-table captions when equidistant.
                    dist = max(0.0, ctop - tbot) + 12.0
                    if dist <= 62.0 and dist < best_dist:
                        best_dist = dist
                        best_idx = c_idx
        else:
            for c_idx in range(len(table_caps)):
                if c_idx not in used_cap_indices:
                    best_idx = c_idx
                    break

        if best_idx is not None:
            used_cap_indices.add(best_idx)
            tbl.caption = str(table_caps[best_idx]["text"])
            table_caps[best_idx]["table_index"] = tbl.table_index


def _extract_table_caption_number(caption: str | None) -> str | None:
    """Extract normalized table number from caption (e.g. ``Table 1 (continued)`` -> ``'1'``)."""
    if not caption:
        return None
    m = (
        _CAPTION_LINE_RE.match(caption)
        or _CAPTION_CONT_ONLY_RE.match(caption)
        or _CAPTION_HEADER_ONLY_RE.match(caption)
    )
    if m is not None and _classify_caption_kind(m.group("prefix")) == "table":
        return m.group("label").strip().lower()
    return None


def _is_continuation_caption(caption: str | None) -> bool:
    """Return True when a table caption explicitly signals continuation (EN/TR)."""
    if not caption:
        return False
    return _CONTINUATION_CAPTION_RE.search(caption) is not None


def _table_headers_overlap(prev_headers: list[str], curr_headers: list[str]) -> bool:
    """Return True when two same-width header rows share overlapping column labels."""
    if not prev_headers or len(prev_headers) != len(curr_headers):
        return False
    non_empty = 0
    matched = 0
    for ph, ch in zip(prev_headers, curr_headers, strict=True):
        np = fold_tr(_clean_cell(ph), ascii_fold=True)
        nc = fold_tr(_clean_cell(ch), ascii_fold=True)
        if not np and not nc:
            continue
        non_empty += 1
        if np and nc and (
            np == nc or (len(np) >= 3 and len(nc) >= 3 and (np in nc or nc in np))
        ):
            matched += 1
    if non_empty == 0:
        return False
    min_matches = 2 if non_empty >= 2 else 1
    return matched >= min_matches and (matched / non_empty) >= 0.6


def _merge_multipage_tables(
    pages_tables: dict[int, list[ExtractedTable]],
    page_count: int,
    all_captions: list[dict[str, Any]] | None = None,
) -> tuple[list[ExtractedTable], dict[int, list[ExtractedTable]], dict[str, list[int]]]:
    """Merge consecutive-page continuation tables (``page_no == prev_page + 1``) into one table.

    Triggers when the first table on ``page_no`` continues the last table on ``page_no - 1`` via:
    1. An explicit EN/TR continuation caption (``(continued)``, ``(cont.)``, ``(devamı)``,
       ``(devam)``) without conflicting table numbers, OR
    2. Matching column count (``>= 2``) and overlapping header columns without a new conflicting
       table caption.
    Single-page tables remain untouched with empty ``continued_pages`` metadata.
    """
    merged_all: list[ExtractedTable] = []
    merged_by_page: dict[int, list[ExtractedTable]] = {p: [] for p in range(1, page_count + 1)}
    old_to_new_idx: dict[int, int] = {}
    continued_by_idx: dict[int, list[int]] = {}

    prev_tbl: ExtractedTable | None = None
    prev_last_page = -1
    prev_new_idx = -1

    for page_no in range(1, page_count + 1):
        cur_list = pages_tables.get(page_no, [])
        if not cur_list:
            prev_tbl = None
            prev_last_page = -1
            prev_new_idx = -1
            continue

        for pos_on_page, tbl in enumerate(cur_list):
            should_merge = False
            hdr_overlap = False
            if pos_on_page == 0 and prev_tbl is not None and page_no == prev_last_page + 1:
                prev_num = _extract_table_caption_number(prev_tbl.caption)
                curr_num = _extract_table_caption_number(tbl.caption)
                is_cont_cap = _is_continuation_caption(tbl.caption)
                prev_ncols = len(prev_tbl.headers)
                curr_ncols = len(tbl.headers)
                same_ncols = prev_ncols >= 2 and curr_ncols == prev_ncols
                hdr_overlap = _table_headers_overlap(prev_tbl.headers, tbl.headers)

                conflicting_numbers = (
                    prev_num is not None and curr_num is not None and prev_num != curr_num
                )
                if is_cont_cap and not conflicting_numbers:
                    if same_ncols or (
                        prev_ncols >= 2 and curr_ncols >= 2 and abs(prev_ncols - curr_ncols) <= 1
                    ):
                        should_merge = True
                elif (
                    not is_cont_cap
                    and same_ncols
                    and hdr_overlap
                    and (tbl.caption is None or (prev_num is not None and curr_num == prev_num))
                ):
                    should_merge = True

            if should_merge and prev_tbl is not None:
                width = max(len(prev_tbl.headers), len(tbl.headers))
                if len(prev_tbl.headers) < width:
                    prev_tbl.headers.extend([""] * (width - len(prev_tbl.headers)))
                    for row in prev_tbl.rows:
                        if len(row) < width:
                            row.extend([""] * (width - len(row)))
                if hdr_overlap:
                    incoming_rows = [
                        [*r, *([""] * (width - len(r)))] for r in tbl.rows
                    ]
                else:
                    incoming_rows = [
                        [*tbl.headers, *([""] * (width - len(tbl.headers)))],
                        *([*r, *([""] * (width - len(r)))] for r in tbl.rows),
                    ]
                prev_tbl.rows.extend(incoming_rows)
                if prev_tbl.caption is None and tbl.caption is not None:
                    prev_tbl.caption = tbl.caption
                old_to_new_idx[tbl.table_index] = prev_new_idx
                continued_by_idx.setdefault(prev_new_idx, []).append(page_no)
                prev_last_page = page_no
            else:
                new_idx = len(merged_all)
                cloned = tbl.model_copy(
                    update={
                        "table_index": new_idx,
                        "headers": list(tbl.headers),
                        "rows": [list(r) for r in tbl.rows],
                    }
                )
                old_to_new_idx[tbl.table_index] = new_idx
                merged_all.append(cloned)
                merged_by_page[page_no].append(cloned)
                prev_tbl = cloned
                prev_last_page = page_no
                prev_new_idx = new_idx

    if all_captions:
        for cap in all_captions:
            old_i = cap.get("table_index")
            if isinstance(old_i, int) and old_i in old_to_new_idx:
                cap["table_index"] = old_to_new_idx[old_i]

    continued_meta = {str(idx): pgs for idx, pgs in continued_by_idx.items()}
    return merged_all, merged_by_page, continued_meta


def _safe_geom_seq(obj: Any, attr: str) -> list[dict[str, Any]] | None:
    """Return a list of geometry dicts from a pdfplumber page attribute, or ``None`` if absent."""
    val = getattr(obj, attr, None)
    if isinstance(val, (list, tuple)):
        return [item for item in val if isinstance(item, dict)]
    return None


def _page_has_table_geometry(p_page: Any, page_width: float) -> bool:
    """Graphical-rule fast gate (R23-050): skip slow table extraction on pure-prose pages."""
    min_h_rule = max(20.0, 0.10 * page_width) if page_width > 0.0 else 20.0
    lines = _safe_geom_seq(p_page, "lines")
    rects = _safe_geom_seq(p_page, "rects")
    edges = _safe_geom_seq(p_page, "edges")

    if lines is None and rects is None and edges is None:
        return False

    for ln in lines or ():
        try:
            x0, x1 = float(ln["x0"]), float(ln["x1"])
            top, bot = float(ln["top"]), float(ln["bottom"])
        except (KeyError, TypeError, ValueError):
            continue
        if abs(bot - top) <= 4.0 and (x1 - x0) >= min_h_rule:
            return True
        if abs(x1 - x0) <= 4.0 and (bot - top) >= 12.0:
            return True

    for rc in rects or ():
        try:
            x0, x1 = float(rc["x0"]), float(rc["x1"])
            top, bot = float(rc["top"]), float(rc["bottom"])
        except (KeyError, TypeError, ValueError):
            continue
        w, h = x1 - x0, bot - top
        if (0.0 <= h <= 4.0 and w >= min_h_rule) or (0.0 <= w <= 4.0 and h >= 12.0):
            return True
        if w >= 20.0 and h >= 8.0:
            return True

    for ed in edges or ():
        try:
            x0, x1 = float(ed["x0"]), float(ed["x1"])
            top, bot = float(ed["top"]), float(ed["bottom"])
        except (KeyError, TypeError, ValueError):
            continue
        if abs(bot - top) <= 4.0 and (x1 - x0) >= min_h_rule:
            return True
        if abs(x1 - x0) <= 4.0 and (bot - top) >= 12.0:
            return True

    return False


def _collect_wide_horizontal_rules(
    p_page: Any,
    page_width: float,
    *,
    min_width_ratio: float = 0.35,
) -> list[tuple[float, float, float, float]]:
    """Collect deduplicated wide horizontal rules (lines + thin rects) for booktabs detection."""
    if page_width <= 0.0:
        return []
    min_w = min_width_ratio * page_width
    rules: list[tuple[float, float, float, float]] = []

    lines = _safe_geom_seq(p_page, "lines") or []
    for ln in lines:
        try:
            x0, x1 = float(ln["x0"]), float(ln["x1"])
            top, bot = float(ln["top"]), float(ln["bottom"])
        except (KeyError, TypeError, ValueError):
            continue
        if abs(bot - top) <= 2.5 and (x1 - x0) >= min_w:
            rules.append((x0, min(top, bot), x1, max(top, bot)))

    # LaTeX \toprule/\midrule/\bottomrule are frequently emitted as thin filled rectangles.
    rects = _safe_geom_seq(p_page, "rects") or []
    for rc in rects:
        try:
            x0, x1 = float(rc["x0"]), float(rc["x1"])
            top, bot = float(rc["top"]), float(rc["bottom"])
        except (KeyError, TypeError, ValueError):
            continue
        if 0.0 <= (bot - top) <= 4.0 and (x1 - x0) >= min_w:
            rules.append((x0, top, x1, bot))

    if not rules:
        edges = _safe_geom_seq(p_page, "edges") or []
        for ed in edges:
            if ed.get("object_type") == "rect":
                continue
            try:
                x0, x1 = float(ed["x0"]), float(ed["x1"])
                top, bot = float(ed["top"]), float(ed["bottom"])
            except (KeyError, TypeError, ValueError):
                continue
            if abs(bot - top) <= 2.5 and (x1 - x0) >= min_w:
                rules.append((x0, min(top, bot), x1, max(top, bot)))

    return _dedup_horizontal_rules(rules)


def _cluster_booktabs_envelopes(
    h_rules: list[tuple[float, float, float, float]],
    page_width: float,
    caption_ys: list[float] | None = None,
) -> list[list[tuple[float, float, float, float]]]:
    """Cluster aligned horizontal rules into per-table booktabs envelopes."""
    if len(h_rules) < 2:
        return []
    x_tol = max(18.0, 0.05 * page_width)
    cap_ys = sorted(caption_ys or [])

    # First partition by compatible horizontal span [x0, x1] (e.g., left-col vs right-col vs full).
    span_groups: list[list[tuple[float, float, float, float]]] = []
    for rule in sorted(h_rules, key=lambda r: (r[1], r[0])):
        rx0, _rtop, rx1, _rbot = rule
        placed = False
        for grp in span_groups:
            gx0 = min(r[0] for r in grp)
            gx1 = max(r[2] for r in grp)
            if abs(rx0 - gx0) <= x_tol and abs(rx1 - gx1) <= x_tol:
                grp.append(rule)
                placed = True
                break
        if not placed:
            span_groups.append([rule])

    envelopes: list[list[tuple[float, float, float, float]]] = []
    for grp in span_groups:
        if len(grp) < 2:
            continue
        grp.sort(key=lambda r: r[1])
        cur: list[tuple[float, float, float, float]] = [grp[0]]
        for idx in range(1, len(grp)):
            prev_bot = cur[-1][3]
            nxt = grp[idx]
            nxt_top = nxt[1]
            remaining = len(grp) - idx
            gap = nxt_top - prev_bot
            has_caption_between = any(prev_bot + 2.0 < cy < nxt_top - 2.0 for cy in cap_ys)
            should_split = (
                len(cur) >= 2
                and remaining >= 2
                and gap >= 30.0
                and (has_caption_between or (len(cur) >= 3 and gap >= 80.0))
            )
            if should_split:
                if (cur[-1][3] - cur[0][1]) >= 12.0:
                    envelopes.append(cur)
                cur = [nxt]
            else:
                cur.append(nxt)
        if len(cur) >= 2 and (cur[-1][3] - cur[0][1]) >= 12.0:
            envelopes.append(cur)
    return envelopes


def _clean_table_matrix(raw_rows: list[list[Any]]) -> list[list[str]]:
    """Clean cell whitespace, drop empty spacer rows, and drop all-empty spacer columns."""
    cleaned = [
        [_clean_cell(c) for c in row]
        for row in raw_rows
        if row and any(_clean_cell(c) for c in row)
    ]
    if not cleaned:
        return []
    max_cols = max(len(r) for r in cleaned)
    padded = [r + [""] * (max_cols - len(r)) for r in cleaned]
    keep_cols = [c for c in range(max_cols) if any(row[c] for row in padded)]
    if not keep_cols:
        return []
    return [[row[c] for c in keep_cols] for row in padded]


def _extract_booktabs_table_rows_lossless(
    cropped: Any,
    tbl_obj: Any,
    env_x0: float,
    env_x1: float,
) -> list[tuple[float, list[str]]]:
    """Extract rows from a Pass-2 booktabs Table, repairing clipped outer-column headers/cells.

    Returns ``[(row_center_y, cleaned_cells), ...]`` for non-empty rows.
    """
    raw_rows = tbl_obj.extract() or []
    tbl_rows = getattr(tbl_obj, "rows", None) or []
    tbl_bbox = getattr(tbl_obj, "bbox", None)
    tbl_cells = getattr(tbl_obj, "cells", None) or []

    # Check if text-strategy column edges clipped any leftmost/rightmost word (e.g. wide header
    # above narrower numeric data columns like "F1 Score" -> "F1 Sc").
    repaired_rows: list[tuple[float, list[str]]] | None = None
    extract_words_fn = getattr(cropped, "extract_words", None)
    if (
        callable(extract_words_fn)
        and tbl_bbox is not None
        and len(tbl_bbox) == 4
        and tbl_rows
        and tbl_cells
    ):
        words = extract_words_fn() or []
        bx0, _btop, bx1, _bbot = (
            float(tbl_bbox[0]),
            float(tbl_bbox[1]),
            float(tbl_bbox[2]),
            float(tbl_bbox[3]),
        )
        has_edge_clip = any(
            float(w["x0"]) < bx0 - 0.5 or float(w["x1"]) > bx1 + 0.5 for w in words
        )
        col_lefts = sorted({round(float(c[0]), 1) for c in tbl_cells if c is not None})
        if has_edge_clip and len(col_lefts) >= 2 and words:
            col_bounds = [
                min(env_x0, col_lefts[0] - 2.0),
                *[x - 1.5 for x in col_lefts[1:]],
                max(env_x1, bx1 + 2.0),
            ]
            n_cols = len(col_bounds) - 1
            rebuilt: list[tuple[float, list[str]]] = []
            for row_obj in tbl_rows:
                rb = getattr(row_obj, "bbox", None)
                if not (rb and len(rb) == 4):
                    continue
                rtop, rbot = float(rb[1]), float(rb[3])
                row_cy = (rtop + rbot) / 2.0
                buckets: list[list[tuple[float, str]]] = [[] for _ in range(n_cols)]
                for w in words:
                    w_cy = (float(w["top"]) + float(w["bottom"])) / 2.0
                    if not (rtop - 1.5 <= w_cy <= rbot + 1.5):
                        continue
                    w_x0 = float(w["x0"])
                    col_i = bisect.bisect_right(col_bounds, w_x0) - 1
                    col_i = max(0, min(col_i, n_cols - 1))
                    buckets[col_i].append((w_x0, str(w["text"])))
                cells = [
                    _clean_cell(" ".join(txt for _, txt in sorted(bkt, key=lambda p: p[0])))
                    for bkt in buckets
                ]
                if any(cells):
                    rebuilt.append((row_cy, cells))
            if rebuilt:
                repaired_rows = rebuilt

    if repaired_rows is not None:
        return repaired_rows

    out: list[tuple[float, list[str]]] = []
    for idx, row in enumerate(raw_rows):
        cells = [_clean_cell(c) for c in row] if row else []
        if not any(cells):
            continue
        if idx < len(tbl_rows) and getattr(tbl_rows[idx], "bbox", None):
            rb = tbl_rows[idx].bbox
            row_cy = (float(rb[1]) + float(rb[3])) / 2.0
        else:
            row_cy = float(idx)
        out.append((row_cy, cells))
    return out


def _extract_page_tables_two_pass(
    p_page: Any,
    *,
    page_no: int,
    start_table_index: int,
    page_width: float,
    page_height: float,
    caption_ys: list[float] | None = None,
) -> tuple[list[ExtractedTable], int, int]:
    """Two-pass academic table extraction: Pass 1 gridded (`lines/lines`), Pass 2 booktabs.

    Returns ``(tables, gridded_count, booktabs_count)``.
    """
    page_tbls: list[ExtractedTable] = []
    table_idx = start_table_index
    gridded_count = 0
    booktabs_count = 0

    # Pass 1: Standard gridded tables (horizontal + vertical lines).
    find_tables_fn = getattr(p_page, "find_tables", None)
    found_gridded = find_tables_fn() if callable(find_tables_fn) else None
    if isinstance(found_gridded, list) and found_gridded:
        for tbl_obj in found_gridded:
            raw = tbl_obj.extract() or []
            cleaned = _clean_table_matrix(raw)
            if not cleaned:
                continue
            tb = getattr(tbl_obj, "bbox", None)
            bbox_tuple: tuple[float, float, float, float] | None = None
            if tb is not None and len(tb) == 4:
                bbox_tuple = (
                    round(float(tb[0]), 2),
                    round(float(tb[1]), 2),
                    round(float(tb[2]), 2),
                    round(float(tb[3]), 2),
                )
            page_tbls.append(
                ExtractedTable(
                    page_no=page_no,
                    table_index=table_idx,
                    headers=cleaned[0],
                    rows=cleaned[1:] if len(cleaned) > 1 else [],
                    bbox=bbox_tuple,
                    strategy="gridded",
                )
            )
            table_idx += 1
            gridded_count += 1
        return page_tbls, gridded_count, booktabs_count

    if found_gridded is None:
        raw_tables = p_page.extract_tables() or []
        if isinstance(raw_tables, list) and raw_tables:
            for tbl in raw_tables:
                cleaned = _clean_table_matrix(tbl)
                if not cleaned:
                    continue
                page_tbls.append(
                    ExtractedTable(
                        page_no=page_no,
                        table_index=table_idx,
                        headers=cleaned[0],
                        rows=cleaned[1:] if len(cleaned) > 1 else [],
                        strategy="gridded",
                    )
                )
                table_idx += 1
                gridded_count += 1
            return page_tbls, gridded_count, booktabs_count

    # Pass 2: Academic 3-line / booktabs tables (>= 2 wide horizontal rules >= 35% page width).
    wide_h_rules = _collect_wide_horizontal_rules(p_page, page_width, min_width_ratio=0.35)
    if len(wide_h_rules) < 2:
        return page_tbls, gridded_count, booktabs_count

    within_bbox_fn = getattr(p_page, "within_bbox", None)
    if not callable(within_bbox_fn):
        return page_tbls, gridded_count, booktabs_count

    clusters = _cluster_booktabs_envelopes(wide_h_rules, page_width, caption_ys=caption_ys)
    for cluster in clusters:
        env_x0 = max(0.0, min(r[0] for r in cluster) - 4.0)
        env_top = max(0.0, min(r[1] for r in cluster) - 2.0)
        env_x1 = min(page_width, max(r[2] for r in cluster) + 4.0)
        env_bot = min(page_height, max(r[3] for r in cluster) + 2.0)
        if env_x1 <= env_x0 + 10.0 or env_bot <= env_top + 10.0:
            continue
        cropped = within_bbox_fn((env_x0, env_top, env_x1, env_bot))
        env_bbox = (round(env_x0, 2), round(env_top, 2), round(env_x1, 2), round(env_bot, 2))

        c_find = getattr(cropped, "find_tables", None)
        found_bt = c_find(table_settings=_BOOKTABS_TABLE_SETTINGS) if callable(c_find) else None

        extracted_batches: list[list[tuple[float, list[str]]]] = []
        if isinstance(found_bt, list) and found_bt:
            for bt_obj in found_bt:
                rows_y = _extract_booktabs_table_rows_lossless(cropped, bt_obj, env_x0, env_x1)
                if rows_y:
                    extracted_batches.append(rows_y)
        else:
            raw_bt = cropped.extract_tables(table_settings=_BOOKTABS_TABLE_SETTINGS) or []
            for raw_tbl in raw_bt:
                cleaned_m = _clean_table_matrix(raw_tbl)
                if cleaned_m:
                    extracted_batches.append([(float(i), r) for i, r in enumerate(cleaned_m)])

        for rows_with_y in extracted_batches:
            matrix = _clean_table_matrix([r for _, r in rows_with_y])
            if len(matrix) < 2 or max(len(r) for r in matrix) < 2:
                continue

            # If a 3-rule booktabs table has 2-3 header lines between toprule & midrule, merge them.
            headers = matrix[0]
            data_rows = matrix[1:]
            if len(cluster) >= 3 and len(rows_with_y) == len(matrix):
                top_r_top = cluster[0][1]
                mid_r_bot = cluster[1][3]
                hdr_indices = [
                    i
                    for i, (ry, _) in enumerate(rows_with_y)
                    if top_r_top - 1.0 <= ry <= mid_r_bot + 1.0
                ]
                if 2 <= len(hdr_indices) <= 3 and len(hdr_indices) < len(matrix):
                    last_h = max(hdr_indices)
                    merged_hdr = [
                        _clean_cell(" ".join(matrix[hi][ci] for hi in range(last_h + 1)))
                        for ci in range(len(matrix[0]))
                    ]
                    headers = merged_hdr
                    data_rows = matrix[last_h + 1 :]

            if not data_rows:
                continue
            page_tbls.append(
                ExtractedTable(
                    page_no=page_no,
                    table_index=table_idx,
                    headers=headers,
                    rows=data_rows,
                    bbox=env_bbox,
                    strategy="booktabs",
                )
            )
            table_idx += 1
            booktabs_count += 1

    return page_tbls, gridded_count, booktabs_count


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
    all_captions: list[dict[str, Any]] = []
    all_footnotes: list[str] = []
    warnings: list[str] = []
    stripped_boilerplate: list[dict[str, Any]] = []
    hidden_text_stripped: list[dict[str, Any]] = []
    layout_modes: dict[str, str] = {}

    raw_pdfium_texts: list[str] = []
    page_sizes: list[tuple[float, float]] = []
    raw_boxes_per_page: list[list[_TextBox]] = []
    margin_stripped_per_page: list[list[dict[str, Any]]] = []
    page_has_graphics: list[bool] = []
    page_h_rules_td: list[list[tuple[float, float, float, float]]] = []
    page_figure_boxes_td: list[list[tuple[float, float, float, float]]] = []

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
                crop_box = _get_page_crop_box(page, width_f, height_f)
                filled_paths, has_graphics, h_rules_td, fig_boxes_td = _inspect_page_graphics(
                    page, height_f, width_pt=width_f
                )
                page_has_graphics.append(has_graphics)
                page_h_rules_td.append(h_rules_td)
                page_figure_boxes_td.append(fig_boxes_td)
                textpage = page.get_textpage()
                try:
                    raw_text = textpage.get_text_range() or ""
                    boxes, margin_stripped, page_hidden, visible_raw = _extract_pdfium_boxes(
                        textpage,
                        width_f,
                        height_f,
                        raw_text=raw_text,
                        crop_box=crop_box,
                        filled_paths=filled_paths,
                    )
                finally:
                    textpage.close()

                for item in margin_stripped:
                    stripped_boilerplate.append({"page_no": idx + 1, **item})
                for h_item in page_hidden:
                    hidden_text_stripped.append({"page_no": idx + 1, **h_item})

                norm_raw = visible_raw.replace("\r\n", "\n").replace("\r", "\n")
                raw_pdfium_texts.append(norm_raw)
                raw_boxes_per_page.append(boxes)
                margin_stripped_per_page.append(margin_stripped)
            finally:
                page.close()
    finally:
        pdf_doc.close()

    # Build in-document compound lexicon from visible text before line joining
    compound_lexicon = _extract_compound_lexicon("\n".join(raw_pdfium_texts))

    # Strip cross-page boilerplate (headers, footers, verso-recto, page numbers) BEFORE
    # footnote detachment, _is_multicolumn_page(), and _xycut_order_with_status() (PDF-05).
    deboilerplate_boxes_per_page, cross_page_stripped = _strip_cross_page_boilerplate(
        raw_boxes_per_page, page_sizes
    )
    raw_boxes_per_page.clear()
    stripped_boilerplate.extend(cross_page_stripped)

    cross_stripped_by_page: dict[int, int] = {}
    for entry in cross_page_stripped:
        pno = int(entry.get("page_no", 0))
        cross_stripped_by_page[pno] = cross_stripped_by_page.get(pno, 0) + len(
            _WS_COLLAPSE_RE.sub("", str(entry.get("text", "")))
        )

    # Pre-scan table caption Y-coordinates so pdfplumber booktabs splitting AND XY-Cut++
    # pre-masking share identical stacked-table boundaries.
    prelim_cap_ys_by_page: dict[int, list[float]] = {
        idx: _prelim_table_caption_ys(boxes)
        for idx, boxes in enumerate(deboilerplate_boxes_per_page, start=1)
        if boxes
    }

    # Open pdfplumber BEFORE XY-Cut++ ONLY when tables are requested OR a page had empty
    # pypdfium2 text, so detected table bboxes feed directly into XY-Cut++ pre-masking.
    empty_pages = {i + 1 for i, t in enumerate(raw_pdfium_texts) if not t.strip()}
    plumber_tables_by_page: dict[int, list[ExtractedTable]] = {}
    plumber_fallback_texts: dict[int, str] = {}
    used_plumber_text = False
    fast_gate_skipped_pages = 0
    gridded_tables_count = 0
    booktabs_tables_count = 0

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
                            zw_fb = len(_STEALTH_ZERO_WIDTH_RE.findall(fb))
                            if zw_fb:
                                fb = _STEALTH_ZERO_WIDTH_RE.sub("", fb)
                                hidden_text_stripped.append(
                                    {
                                        "page_no": idx,
                                        "reason": "stealth_zero_width_chars",
                                        "char_count": zw_fb,
                                        "excerpt": (
                                            f"{zw_fb} stealth zero-width Unicode char(s) stripped"
                                        ),
                                    }
                                )
                            if fb.strip():
                                plumber_fallback_texts[idx] = fb
                                used_plumber_text = True
                        if extract_tables:
                            pw, ph = (
                                page_sizes[idx - 1]
                                if idx - 1 < len(page_sizes)
                                else (
                                    float(getattr(p_page, "width", 0.0) or 0.0),
                                    float(getattr(p_page, "height", 0.0) or 0.0),
                                )
                            )
                            is_real_plumber = isinstance(p_page, pdfplumber.page.Page)
                            has_pdfium_gfx = (
                                page_has_graphics[idx - 1]
                                if idx - 1 < len(page_has_graphics)
                                else True
                            )
                            # Graphical-Rule Fast Gate (R23-050): skip pure-prose pages cleanly.
                            if is_real_plumber and not has_pdfium_gfx:
                                fast_gate_skipped_pages += 1
                                plumber_tables_by_page[idx] = []
                            elif not _page_has_table_geometry(p_page, pw):
                                fast_gate_skipped_pages += 1
                                plumber_tables_by_page[idx] = []
                            else:
                                page_tbls, n_grid, n_bt = _extract_page_tables_two_pass(
                                    p_page,
                                    page_no=idx,
                                    start_table_index=table_idx,
                                    page_width=pw,
                                    page_height=ph,
                                    caption_ys=prelim_cap_ys_by_page.get(idx, []),
                                )
                                table_idx += len(page_tbls)
                                gridded_tables_count += n_grid
                                booktabs_tables_count += n_bt
                                plumber_tables_by_page[idx] = page_tbls
                    finally:
                        p_page.flush_cache()
        except Exception as exc:  # noqa: BLE001
            warnings.append(f"pdfplumber table/fallback inspection warning: {exc}")

    # Precompute document-wide median body line height for geometric footnote discrimination.
    prelim_body_heights = [
        b.height
        for page_boxes, (_, hp) in zip(deboilerplate_boxes_per_page, page_sizes, strict=True)
        for b in page_boxes
        if 0.08 * hp <= b.top < 0.80 * hp and b.height >= 3.0
    ]
    prelim_doc_median_h = statistics.median(prelim_body_heights) if prelim_body_heights else None

    cleaned_boxes_per_page: list[list[_TextBox]] = []
    footnotes_by_page: dict[int, list[str]] = {}
    for idx, (
        boxes,
        (width_f, height_f),
        norm_raw,
        margin_stripped,
        h_rules_td,
        fig_boxes_td,
    ) in enumerate(
        zip(
            deboilerplate_boxes_per_page,
            page_sizes,
            raw_pdfium_texts,
            margin_stripped_per_page,
            page_h_rules_td,
            page_figure_boxes_td,
            strict=True,
        ),
        start=1,
    ):
        if boxes:
            # Detach bottom-band geometric footnotes BEFORE XY-Cut++ so body reading order
            # never breaks across columns or pages (R23-062).
            body_boxes, page_fns, fn_non_ws = _extract_page_footnotes(
                boxes,
                width_f,
                height_f,
                h_rules_td=h_rules_td,
                doc_median_h=prelim_doc_median_h,
                compound_lexicon=compound_lexicon,
            )
            if page_fns:
                footnotes_by_page[idx] = page_fns
            if body_boxes:
                page_masked = _collect_page_masked_regions(
                    plumber_tables_by_page.get(idx, []),
                    h_rules_td,
                    fig_boxes_td,
                    width_f,
                    height_f,
                    caption_ys=prelim_cap_ys_by_page.get(idx, []),
                )
                if _is_multicolumn_page(body_boxes, width_f):
                    ordered, did_xcut = _xycut_order_with_status(
                        body_boxes, width_f, masked_regions=page_masked
                    )
                    layout_modes[str(idx)] = (
                        "xycut_multicolumn" if did_xcut else "xycut_fallback_1col"
                    )
                else:
                    ordered = _merge_inline_boxes(
                        body_boxes, max_gap=_inline_merge_max_gap(body_boxes, width_f)
                    )
                    layout_modes[str(idx)] = "fast_1col"
            else:
                ordered = []
                layout_modes[str(idx)] = "fast_1col"
            # Page-level pypdfium2 fallback if extraction dropped >25% of visible text
            raw_non_ws = len(_WS_COLLAPSE_RE.sub("", norm_raw))
            box_non_ws = sum(len(_WS_COLLAPSE_RE.sub("", b.text)) for b in ordered)
            margin_non_ws = sum(
                len(_WS_COLLAPSE_RE.sub("", str(m["text"]))) for m in margin_stripped
            )
            cross_non_ws = cross_stripped_by_page.get(idx, 0)
            if (
                raw_non_ws > 20
                and (box_non_ws + margin_non_ws + cross_non_ws + fn_non_ws) < 0.75 * raw_non_ws
            ):
                cleaned_boxes_per_page.append([])
                footnotes_by_page.pop(idx, None)
                layout_modes[str(idx)] = "pypdfium2_raw_fallback"
            else:
                cleaned_boxes_per_page.append(ordered)
        else:
            cleaned_boxes_per_page.append([])
            layout_modes[str(idx)] = "pypdfium2_raw_fallback"

    deboilerplate_boxes_per_page.clear()
    margin_stripped_per_page.clear()
    page_h_rules_td.clear()
    page_figure_boxes_td.clear()

    # Extract structured bilingual captions from ordered boxes before table caption linking.
    captions_by_page: dict[int, list[dict[str, Any]]] = {}
    for idx, ordered_boxes in enumerate(cleaned_boxes_per_page, start=1):
        if ordered_boxes:
            caps = _extract_page_captions(
                ordered_boxes,
                page_no=idx,
                compound_lexicon=compound_lexicon,
            )
            if caps:
                captions_by_page[idx] = caps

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
    in_references_state = [False]
    collected_ref_lines: list[tuple[int, str]] = []
    had_pdfium_text = any(t.strip() for t in raw_pdfium_texts)

    for idx, (raw_text, (width_pt, height_pt)) in enumerate(
        zip(raw_pdfium_texts, page_sizes, strict=True), start=1
    ):
        boxes = cleaned_boxes_per_page[idx - 1]
        cleaned_boxes_per_page[idx - 1] = []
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
        non_ws_total += len(_WS_COLLAPSE_RE.sub("", page_text))
        page_tables = plumber_tables_by_page.get(idx, [])
        page_captions = captions_by_page.get(idx)
        if page_captions is None:
            page_captions = _extract_page_captions(
                [],
                page_no=idx,
                page_text=page_text,
                compound_lexicon=compound_lexicon,
            )
        _attach_table_captions(page_tables, page_captions)
        page_footnotes = footnotes_by_page.get(idx, [])
        all_captions.extend(page_captions)
        all_footnotes.extend(page_footnotes)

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
                captions=page_captions,
                footnotes=page_footnotes,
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
                in_references_state=in_references_state,
                ref_lines_out=collected_ref_lines,
            )
        )

    raw_pdfium_texts.clear()
    cleaned_boxes_per_page.clear()
    full_text = "\n\n".join(full_chunks)
    _extend_section_spans(all_sections, len(full_text))

    page_count = len(pages)
    continued_pages_meta: dict[str, list[int]] = {}
    if extract_tables and plumber_tables_by_page:
        all_tables, merged_tables_by_page, continued_pages_meta = _merge_multipage_tables(
            plumber_tables_by_page, page_count, all_captions
        )
        for pg in pages:
            pg.tables = merged_tables_by_page.get(pg.page_no, [])
        if continued_pages_meta:
            gridded_tables_count = sum(1 for t in all_tables if t.strategy == "gridded")
            booktabs_tables_count = sum(1 for t in all_tables if t.strategy == "booktabs")

    parsed_references = _extract_pdf_references(collected_ref_lines)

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
    if hidden_text_stripped:
        total_hidden_chars = sum(int(e.get("char_count", 0)) for e in hidden_text_stripped)
        reasons = sorted({str(e.get("reason", "unknown")) for e in hidden_text_stripped})
        affected_pages = sorted({int(e.get("page_no", 0)) for e in hidden_text_stripped})
        warnings.append(
            f"{PDF_HIDDEN_TEXT_WARNING_CODE}: Stripped {len(hidden_text_stripped)} "
            f"hidden/invisible span(s) ({total_hidden_chars} chars; reasons={reasons}) "
            f"across page(s) {affected_pages}."
        )

    backend: ParserEngine = (
        "pdfplumber" if (used_plumber_text and not had_pdfium_text) else "pypdfium2"
    )
    resolved_doc_id = doc_id or f"doc-pdf-{digest[:12]}"

    metadata: dict[str, Any] = {
        "filename": target.name,
        "avg_non_ws_chars_per_page": round(avg_chars, 2),
        "layout_modes": layout_modes,
        "stripped_boilerplate": stripped_boilerplate,
        "page_line_spans": page_line_spans,
    }
    if extract_tables:
        table_meta: dict[str, Any] = {
            "fast_gate_skipped_pages": fast_gate_skipped_pages,
            "gridded_tables": gridded_tables_count,
            "booktabs_tables": booktabs_tables_count,
        }
        if continued_pages_meta:
            table_meta["merged_multipage_tables"] = len(continued_pages_meta)
            table_meta["continued_pages"] = continued_pages_meta
        metadata["table_extraction"] = table_meta
    if continued_pages_meta:
        metadata["continued_pages"] = continued_pages_meta
    if parsed_references:
        metadata["parsed_references"] = parsed_references
    if cid_count > 0:
        metadata["cid_artifact_count"] = cid_count
    if hidden_text_stripped:
        metadata["hidden_text_warning_code"] = PDF_HIDDEN_TEXT_WARNING_CODE
        metadata["hidden_text_count"] = len(hidden_text_stripped)
        metadata["hidden_text_stripped"] = hidden_text_stripped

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
        captions=all_captions,
        footnotes=all_footnotes,
        metadata=metadata,
        warnings=warnings,
    )


# ---------------------------------------------------------------------------
# Section Lookup, Bounding Box Lookup & 4-Stage Cached Quote Anchoring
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


def _canonicalize_number_match(m: re.Match[str]) -> str:
    """Canonicalize sign, thousands vs decimal comma, scientific notation, and superscripts."""
    sign = "-" if m.group("sign") else ""
    mantissa = m.group("mantissa")
    # Distinguish thousands separators (1,000 / 1,250.45) from Turkish decimal commas (0,86 / 12,5).
    if "," in mantissa:
        if "." in mantissa or re.fullmatch(r"[1-9]\d{0,2}(?:,\d{3})+", mantissa):
            mantissa = mantissa.replace(",", "")
        else:
            mantissa = mantissa.replace(",", ".")

    sci = m.group("sci") or ""
    sup_exp = m.group("sup_exp") or ""
    pct = m.group("pct") or ""

    exp_str = ""
    if sci:
        sci_norm = sci.translate(_SUPERSCRIPT_TRANS).replace("\u2212", "-").replace(" ", "")
        sci_m = re.search(r"(?:[eE]|10\^?)([+-]?\d+)$", sci_norm)
        if sci_m:
            exp_int = int(sci_m.group(1))
            exp_str = f"e{exp_int}"
    elif sup_exp:
        sup_norm = sup_exp.translate(_SUPERSCRIPT_TRANS)
        try:
            exp_str = f"^{int(sup_norm)}"
        except ValueError:
            exp_str = f"^{sup_norm}"

    return f"{sign}{mantissa}{exp_str}{pct}"


def _extract_numeric_multiset(text: str) -> Counter[str]:
    """Extract normalized numeric tokens (incl. negative signs & sci notation) for parity checks."""
    return Counter(_canonicalize_number_match(m) for m in _NUMBER_TOKEN_RE.finditer(text))


def _extract_negation_multiset(text: str) -> Counter[str]:
    """Extract Turkish/English negation tokens + Turkish negative-verb inflections (R23-036)."""
    folded = fold_tr(text, ascii_fold=True)
    cleaned = folded.replace("'", "").replace("\u2019", "")
    tokens = re.findall(r"[a-z]+", cleaned)
    negs: list[str] = []
    for tok in tokens:
        if tok in _NEGATION_TOKENS:
            negs.append(tok)
        elif (
            len(tok) >= 5
            and tok not in _TR_NEG_VERB_ALLOWLIST
            and _TR_NEG_VERB_RE.match(tok) is not None
        ):
            negs.append(tok)
    return Counter(negs)


_AnchorNormKey = tuple[bool, bool | None, bool, Literal["default", "space", "remove"]]
_ANCHOR_INDEX_MAX_ENTRIES = 16
_ANCHOR_INDEX_LOCK = threading.Lock()
_ANCHOR_INDEX_CACHE: OrderedDict[tuple[str, int, int], DocumentAnchorIndex] = OrderedDict()


class DocumentAnchorIndex:
    """Reusable per-document anchor cache eliminating 25x re-normalization & O(T*W^2) Stage-4 sets.

    Uses full-text-first matching with ``bisect`` page lookup, at most 4 deduplicated
    normalization modes, and a sliding ``Counter`` window with ``quick_ratio()`` prefilter
    for Stage-4 fail-closed ``fuzzy_match`` (R23-042).
    """

    def __init__(self, doc: CanonicalDocument) -> None:
        self.doc_sha256: str = doc.doc_sha256
        self.full_text: str = doc.full_text
        self.page_starts: list[int] = [p.char_start for p in doc.pages]
        self.compound_lexicon: frozenset[str] = _extract_compound_lexicon(doc.full_text)
        self._has_floating_hyphen: bool = bool(_FLOATING_HYPHEN_LINE_RE.search(doc.full_text))
        self._has_hyphen: bool = (
            any(ch in doc.full_text for ch in _ALL_HYPHEN_DASH_CHARS)
            or "\u00ad" in doc.full_text
            or "\ufffe" in doc.full_text
            or "\x02" in doc.full_text
        )
        self._norm_cache: dict[_AnchorNormKey, tuple[str, list[tuple[int, int]]]] = {}
        self._doc_tokens_folded: list[tuple[str, int, int]] | None = None

    def matches_doc(self, doc: CanonicalDocument) -> bool:
        if self.doc_sha256 != doc.doc_sha256 or len(self.page_starts) != len(doc.pages):
            return False
        if self.full_text is not doc.full_text and self.full_text != doc.full_text:
            return False
        return all(
            s == p.char_start for s, p in zip(self.page_starts, doc.pages, strict=True)
        )

    def _locate_page(self, doc: CanonicalDocument, full_offset: int) -> DocumentPage:
        idx = bisect.bisect_right(self.page_starts, full_offset) - 1
        idx = max(0, min(idx, len(doc.pages) - 1))
        return doc.pages[idx]

    def _get_norm_full(
        self,
        fold_case: bool,
        preserve_hyphens: bool | None,
        strip_floating: bool,
        h_mode: Literal["default", "space", "remove"],
    ) -> tuple[str, list[tuple[int, int]]]:
        key: _AnchorNormKey = (fold_case, preserve_hyphens, strip_floating, h_mode)
        cached = self._norm_cache.get(key)
        if cached is not None:
            return cached
        val = normalize_pdf_text(
            self.full_text,
            fold_case=fold_case,
            preserve_hyphens=preserve_hyphens,
            compound_lexicon=self.compound_lexicon,
            strip_floating_hyphens=strip_floating,
            hyphen_mode=h_mode,
        )
        self._norm_cache[key] = val
        return val

    def _get_doc_tokens_folded(
        self,
    ) -> tuple[str, list[tuple[int, int]], list[tuple[str, int, int]]]:
        norm_full, span_map = self._get_norm_full(True, None, self._has_floating_hyphen, "default")
        if self._doc_tokens_folded is None:
            self._doc_tokens_folded = [
                (m.group(0), m.start(), m.end()) for m in _TOKEN_SPAN_RE.finditer(norm_full)
            ]
        return norm_full, span_map, self._doc_tokens_folded

    def _stage4_fuzzy(self, doc: CanonicalDocument, needle: str) -> SourceSpan | None:
        """Stage-4 sliding-Counter fuzzy fallback (STRICTLY ``anchor_verified=False``)."""
        norm_needle, _ = normalize_pdf_text(
            needle,
            fold_case=True,
            compound_lexicon=self.compound_lexicon,
            strip_floating_hyphens=self._has_floating_hyphen,
            hyphen_mode="default",
        )
        if len(norm_needle) < _FUZZY_MIN_CHARS:
            return None
        needle_tokens = _TOKEN_SPAN_RE.findall(norm_needle)
        n_tok = len(needle_tokens)
        if n_tok < _FUZZY_MIN_TOKENS:
            return None

        needle_tok_set = set(needle_tokens)
        needle_set_len = len(needle_tok_set)
        needle_nums = _extract_numeric_multiset(needle)
        needle_negs = _extract_negation_multiset(needle)

        norm_full, span_map, doc_tokens = self._get_doc_tokens_folded()
        total_doc_toks = len(doc_tokens)
        if not norm_full or not span_map or total_doc_toks < _FUZZY_MIN_TOKENS:
            return None

        min_w = max(_FUZZY_MIN_TOKENS, n_tok - 2)
        max_w = n_tok + 2

        # O(T) sliding Counter window of width max_w to find candidate starts with >= 0.75 overlap.
        win_counts: Counter[str] = Counter()
        overlap = 0
        init_end = min(total_doc_toks, max_w)
        for k in range(init_end):
            tok = doc_tokens[k][0]
            if tok in needle_tok_set and win_counts[tok] == 0:
                overlap += 1
            win_counts[tok] += 1

        candidate_starts: list[tuple[float, int]] = []
        max_start = total_doc_toks - min_w
        for start_idx in range(max_start + 1):
            if start_idx > 0:
                out_tok = doc_tokens[start_idx - 1][0]
                win_counts[out_tok] -= 1
                if out_tok in needle_tok_set and win_counts[out_tok] == 0:
                    overlap -= 1
                in_idx = start_idx + max_w - 1
                if in_idx < total_doc_toks:
                    in_tok = doc_tokens[in_idx][0]
                    if in_tok in needle_tok_set and win_counts[in_tok] == 0:
                        overlap += 1
                    win_counts[in_tok] += 1

            if doc_tokens[start_idx][0] not in needle_tok_set:
                continue
            cov = overlap / needle_set_len
            if cov >= 0.75:
                candidate_starts.append((cov, start_idx))

        if not candidate_starts:
            return None

        best_score = 0.0
        best_overlap = 0.0
        best_span: tuple[int, int] | None = None
        best_excerpt = ""

        # Evaluate strongest overlap peaks first (cap scan only after top peaks to guarantee speed)
        candidate_starts.sort(key=lambda item: (-item[0], item[1]))
        for _, start_idx in candidate_starts[:64]:
            win_set: set[str] = set()
            win_match = 0
            limit_end = min(total_doc_toks, start_idx + max_w)
            for end_idx in range(start_idx + 1, limit_end + 1):
                tok = doc_tokens[end_idx - 1][0]
                if tok not in win_set:
                    win_set.add(tok)
                    if tok in needle_tok_set:
                        win_match += 1
                w_len = end_idx - start_idx
                if w_len < min_w:
                    continue
                tok_overlap = win_match / max(needle_set_len, len(win_set))
                if tok_overlap < _FUZZY_MIN_TOKEN_OVERLAP:
                    continue

                norm_start = doc_tokens[start_idx][1]
                norm_end = doc_tokens[end_idx - 1][2]
                win_norm = norm_full[norm_start:norm_end]
                sm = difflib.SequenceMatcher(None, norm_needle, win_norm)
                if sm.real_quick_ratio() < _FUZZY_MIN_CHAR_RATIO:
                    continue
                if sm.quick_ratio() < _FUZZY_MIN_CHAR_RATIO:
                    continue
                ratio = sm.ratio()
                if ratio < _FUZZY_MIN_CHAR_RATIO or ratio <= best_score:
                    continue

                raw_start = span_map[norm_start][0]
                raw_end = span_map[norm_end - 1][1]
                raw_candidate = doc.full_text[raw_start:raw_end]

                # 100% numeric parity & 100% negation parity (including trailing same-clause
                # Turkish/English negation, stopping at punctuation or contrastive conjunctions).
                if _extract_numeric_multiset(raw_candidate) != needle_nums:
                    continue
                if _extract_negation_multiset(raw_candidate) != needle_negs:
                    continue
                trailing_clause = doc.full_text[raw_end : raw_end + 32]
                clause_stop = _CONTRASTIVE_CLAUSE_RE.split(trailing_clause, maxsplit=1)[0]
                if _extract_negation_multiset(clause_stop):
                    continue

                best_score = ratio
                best_overlap = tok_overlap
                best_span = (raw_start, raw_end)
                best_excerpt = raw_candidate[:200]

        if best_span is None:
            return None

        full_start, full_end = best_span
        start_page = self._locate_page(doc, full_start)
        end_page = self._locate_page(doc, max(full_start, full_end - 1))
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

    def anchor_quote(self, doc: CanonicalDocument, quote: str) -> SourceSpan:
        """Locate ``quote`` inside ``doc`` using cached full-text-first matching + Stage 4."""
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

        # Stage 1: Exact substring match directly on full_text + O(log P) bisect page lookup
        pos = self.full_text.find(needle)
        if pos != -1:
            end_pos = pos + len(needle)
            sp = self._locate_page(doc, pos)
            ep = self._locate_page(doc, max(pos, end_pos - 1))
            if sp.page_no == ep.page_no:
                rel_s = max(0, pos - sp.char_start)
                rel_e = min(len(sp.text), max(rel_s, end_pos - sp.char_start))
                if sp.text[rel_s:rel_e] == needle:
                    sec = _find_enclosing_section(doc, page_no=sp.page_no, full_offset=pos)
                    bbox = _lookup_span_bbox(
                        doc, page_no=sp.page_no, char_start=rel_s, char_end=rel_e
                    )
                    return SourceSpan(
                        parser_engine=doc.parser_backend,
                        doc_sha256=doc.doc_sha256,
                        page_no=sp.page_no,
                        bbox=bbox,
                        char_start=rel_s,
                        char_end=rel_e,
                        section_path=sec.title if sec else None,
                        xpath=sec.xpath if sec else None,
                        anchor_status="exact_match",
                    )

        # Stage 2+3 unified: at most 4 deduplicated full-text normalization modes (skip no-ops)
        needle_has_hyphen = any(ch in needle for ch in _ALL_HYPHEN_DASH_CHARS)
        modes: list[_AnchorNormKey] = [
            (False, None, self._has_floating_hyphen, "default"),
            (True, None, self._has_floating_hyphen, "default"),
        ]
        if self._has_hyphen or needle_has_hyphen or self._has_floating_hyphen:
            modes.append((True, False, self._has_floating_hyphen, "remove"))
            modes.append((True, True, self._has_floating_hyphen, "space"))

        for fold_case, preserve_hyphens, strip_floating, h_mode in modes:
            norm_needle, _ = normalize_pdf_text(
                needle,
                fold_case=fold_case,
                preserve_hyphens=preserve_hyphens,
                compound_lexicon=self.compound_lexicon,
                strip_floating_hyphens=strip_floating,
                hyphen_mode=h_mode,
            )
            if not norm_needle:
                continue
            norm_full, span_map = self._get_norm_full(
                fold_case, preserve_hyphens, strip_floating, h_mode
            )
            pos = norm_full.find(norm_needle)
            if pos != -1:
                full_start = span_map[pos][0]
                full_end = span_map[pos + len(norm_needle) - 1][1]
                start_page = self._locate_page(doc, full_start)
                end_page = self._locate_page(doc, max(full_start, full_end - 1))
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

        # Stage 4: Bounded sliding-Counter fuzzy fallback (STRICTLY anchor_verified=False)
        fuzzy = self._stage4_fuzzy(doc, needle)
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


def _get_anchor_index(doc: CanonicalDocument) -> DocumentAnchorIndex:
    """Return a cached ``DocumentAnchorIndex`` for ``doc`` from a bounded thread-safe LRU."""
    key = (doc.doc_sha256, len(doc.full_text), len(doc.pages))
    with _ANCHOR_INDEX_LOCK:
        cached = _ANCHOR_INDEX_CACHE.get(key)
        if cached is not None and cached.matches_doc(doc):
            _ANCHOR_INDEX_CACHE.move_to_end(key)
            return cached
    index = DocumentAnchorIndex(doc)
    with _ANCHOR_INDEX_LOCK:
        _ANCHOR_INDEX_CACHE[key] = index
        _ANCHOR_INDEX_CACHE.move_to_end(key)
        while len(_ANCHOR_INDEX_CACHE) > _ANCHOR_INDEX_MAX_ENTRIES:
            _ANCHOR_INDEX_CACHE.popitem(last=False)
    return index


def anchor_quote(doc: CanonicalDocument, quote: str) -> SourceSpan:
    """Deterministically locate ``quote`` inside ``doc`` and return a ``SourceSpan``.

    Stages:
    1. Exact substring match via cached ``DocumentAnchorIndex`` + bisect page lookup ->
       ``exact_match`` (``anchor_verified=True``)
    2. Unified single-page / cross-page normalized match (<=4 cached modes: ligatures,
       Turkish NFC/OT1, soft/EOL/floating hyphens) -> ``normalized_match``
       (``anchor_verified=True``; sets ``page_end`` / ``page_end_char`` when cross-page)
    3. Bounded sliding-Counter token-window fuzzy fallback with 100% numeric & negation
       parity -> ``fuzzy_match`` (**STRICTLY ``anchor_verified=False``**, fail-closed!)
    4. Otherwise -> ``mismatch`` (``anchor_verified=False``).
    """
    if not quote.strip() or not doc.pages:
        return SourceSpan(
            parser_engine=doc.parser_backend,
            doc_sha256=doc.doc_sha256,
            page_no=None,
            char_start=None,
            char_end=None,
            anchor_status="mismatch",
        )
    return _get_anchor_index(doc).anchor_quote(doc, quote)
