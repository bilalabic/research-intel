"""Canonical TR/EN text folding, DOI normalization, stemming, Markdown & citation ops."""

from __future__ import annotations

import difflib
import re
import unicodedata
import urllib.parse
from pathlib import Path

_TR_ASCII_MAP = str.maketrans(
    {
        "İ": "i",
        "I": "i",
        "ı": "i",
        "Ş": "s",
        "ş": "s",
        "Ğ": "g",
        "ğ": "g",
        "Ç": "c",
        "ç": "c",
        "Ö": "o",
        "ö": "o",
        "Ü": "u",
        "ü": "u",
        "Ø": "o",
        "ø": "o",
        "Ł": "l",
        "ł": "l",
        "ß": "ss",
        "ẞ": "ss",
        "Æ": "ae",
        "æ": "ae",
        "Œ": "oe",
        "œ": "oe",
        "Đ": "d",
        "đ": "d",
        "Ð": "d",
        "ð": "d",
        "Þ": "th",
        "þ": "th",
    }
)

_TR_ANY_CASE_CHARS: frozenset[str] = frozenset("İıŞşĞğÇçÖöÜü")
_TR_LOWER_SPECIFIC_CHARS: frozenset[str] = frozenset("çğıöşüâîû")
_WORD_ALPHA_RE = re.compile(r"[^\W\d_]+")
_UPPER_I_VOWEL_HIATUS_RE = re.compile(r"I[aeiou]")

_HTML_TAG_RE = re.compile(r"</?[A-Za-z][A-Za-z0-9:_-]*+(?:\s++[^<>]*+)?/?>")
_DOI_PREFIX_RE = re.compile(
    r"^(?:https?://(?:(?:dx|www)\.)?doi\.org/|urn:doi:\s*|doi:\s*)",
    re.IGNORECASE,
)
_DOI_QUERY_RE = re.compile(r"\?(?:[^#\s]*=[^#\s]*|utm_[^\s]*).*$", re.IGNORECASE)
_FENCE_OPEN_RE = re.compile(r"^\s*(`{3,}|~{3,})(.*)$")
_FENCE_CLOSE_RE = re.compile(r"^\s*(`{3,}|~{3,})[ \t]*$")
_TABLE_SEP_RE = re.compile(r"^\s*\|?(?:\s*:?-{3,}:?\s*\|)+\s*:?-{3,}:?\s*\|?\s*$")
_SINGLE_COL_SEP_RE = re.compile(r"^\s*\|\s*:?-{3,}:?\s*\|\s*$")

GENERATED_REPORT_MARKER = "<!-- ri-generated-report -->"
GENERATED_REPORT_FILENAMES: frozenset[str] = frozenset(
    {"ai-disclosure.md", "living-watch.md", "living-watch-report.md"}
)
GENERATED_REPORT_PREFIXES: tuple[str, ...] = ("ai-disclosure-", "living-watch-")
_PROTECTED_MANUSCRIPT_NAMES: frozenset[str] = frozenset(
    {
        "manuscript.md",
        "paper.md",
        "draft.md",
        "proposal.md",
        "report.md",
        "thesis.md",
        "results.md",
        "systematic-review.md",
        "review-protocol.md",
        "tybs-application.md",
        "final-report.md",
        "article.md",
        "dissertation.md",
        "grant.md",
    }
)
_PROTECTED_MANUSCRIPT_DIRS: frozenset[str] = frozenset(
    {"drafts", "manuscript", "chapters", "sections", "final", "paper", "thesis", "proposal"}
)

_NOT_AUTHORS: frozenset[str] = frozenset(
    {
        "ocak",
        "şubat",
        "mart",
        "nisan",
        "mayıs",
        "haziran",
        "temmuz",
        "ağustos",
        "eylül",
        "ekim",
        "kasım",
        "aralık",
        "january",
        "february",
        "march",
        "april",
        "may",
        "june",
        "july",
        "august",
        "september",
        "october",
        "november",
        "december",
        "kanun",
        "kanunun",
        "tebliği",
        "tablo",
        "şekil",
        "bölüm",
        "table",
        "figure",
        "section",
    }
)

_TR_SUFFIX = r"(?:['’][a-zçğıöşü]+)?"
_YEAR_PAT = r"(?:(?:18|19|20)\d{2}[a-z]?|t\.y\.|n\.d\.)"
_YEAR_SINGLE_RE = re.compile(_YEAR_PAT)
_PAREN_LEAD_PREFIX_RE = re.compile(
    r"^(?:bkz\.|ör\.|örn\.|karş\.|see\s+also|see|cf\.|e\.g\.,?|i\.e\.,?)\s+",
    re.IGNORECASE,
)
_PAREN_PART_RE = re.compile(
    rf"^\s*([^,()]+?)\s*,\s*({_YEAR_PAT}(?:\s*,\s*{_YEAR_PAT})*)"
    r"(?:\s*,\s*(?:s\.|ss\.|p\.|pp\.|ch\.|böl\.|sf\.)[^;]*)?\s*$",
)
_AUTHOR_TRAILING_NOISE_RE = re.compile(
    rf"(?:\s+(?:vd\.{_TR_SUFFIX}|ve\s+(?:diğ\.|ark\.|diğerleri){_TR_SUFFIX}|"
    rf"et\s+al\.{_TR_SUFFIX}|(?:ve|and|&)\s+.*$))",
    re.IGNORECASE,
)

# Inline nobiliary particles: multi-word particles and unambiguous van/von/del/du in any case,
# plus capitalized De/Da/Di/La/Le/El/Al (protecting lowercase Turkish "da"/"de" clitics).
_INLINE_NOBILIARY_PAT = (
    r"(?:(?i:van\s+der|van\s+den|van\s+de|de\s+la|de\s+los|de\s+las|von\s+der|van|von|del|du)|"
    r"De|Da|Di|La|Le|El|Al)"
)
# Parenthetical nobiliary particles appear at citation start (zero Turkish clitic ambiguity).
_PAREN_NOBILIARY_PAT = (
    r"(?:van\s+der|van\s+den|van\s+de|de\s+la|de\s+los|de\s+las|von\s+der|"
    r"van|von|de|del|di|da|du|la|le|el|al)"
)
_PAREN_NOBILIARY_CASE_RE = re.compile(
    rf"^(?:(?i:{_PAREN_NOBILIARY_PAT})\s+)[A-ZÇĞİÖŞÜ][\wçğıöşü-]+"
)
_FOLDED_NOBILIARY_PREFIX_RE = re.compile(
    rf"^({_PAREN_NOBILIARY_PAT})\s+([^\s,;()]+)",
    re.IGNORECASE,
)

_INLINE_CITE_RE = re.compile(
    rf"(?<!\w)((?:{_INLINE_NOBILIARY_PAT}\s+)?[A-ZÇĞİÖŞÜ][\wçğıöşü-]+){_TR_SUFFIX}"
    rf"(?:\s+(?:vd\.{_TR_SUFFIX}|ve\s+(?:diğ\.|ark\.|diğerleri){_TR_SUFFIX}|"
    rf"et\s+al\.{_TR_SUFFIX}|"
    rf"(?:ve|and|&)\s+(?:{_INLINE_NOBILIARY_PAT}\s+)?[A-ZÇĞİÖŞÜ][\wçğıöşü-]+{_TR_SUFFIX}))?"
    rf"\s*\(\s*({_YEAR_PAT}(?:\s*,\s*{_YEAR_PAT})*)\s*\)"
)

_STATUTE_CITE_RE = re.compile(r"\b(\d{4})\s+sayılı\s+Kanun(?:un)?\s*\((\d{4})\)")

_TR_CASE_CLASSES: dict[str, str] = {
    "i": "[iİ]",
    "ı": "[ıI]",
    "ş": "[şŞ]",
    "ğ": "[ğĞ]",
    "ç": "[çÇ]",
    "ö": "[öÖ]",
    "ü": "[üÜ]",
}

# Bilingual zero-dep stemmer constants
_TR_BACK_VOWELS: frozenset[str] = frozenset("aıou")
_TR_FRONT_VOWELS: frozenset[str] = frozenset("eiöü")
_ALL_VOWELS: frozenset[str] = frozenset("aeıioöuü")
_TR_VOICELESS: frozenset[str] = frozenset("fstkçcşhp")
_EN_VOWELS: frozenset[str] = frozenset("aeiouy")
_EN_DOUBLE_CONSONANTS: frozenset[str] = frozenset({"b", "d", "f", "g", "m", "n", "p", "r", "t"})
_TR_KEEP_FINAL_G_SUFFIXES: tuple[str, ...] = ("log", "gog")


def _lower_word_tr(word: str) -> str:
    """Lowercase an NFC word with Turkish I/İ awareness (keeping Ioannidis -> ioannidis)."""
    if "I" not in word:
        return word.replace("İ", "i").lower()
    if any(ch in _TR_ANY_CASE_CHARS for ch in word) or len(word) == 1 or word.isupper():
        return word.replace("İ", "i").replace("I", "ı").lower()
    # Mixed-case pure-ASCII word containing lowercase 'i' or vowel hiatus after 'I'
    # (e.g. "Ioannidis", "Introduction", "International") uses dotted lowercase 'i'.
    if "i" in word or _UPPER_I_VOWEL_HIATUS_RE.search(word):
        return word.lower()
    return word.replace("I", "ı").lower()


def fold_tr(text: str | None, *, ascii_fold: bool = True, locale: str = "tr") -> str:
    """Fold Turkish dotted/dotless I and diacritics deterministically (NFC/NFD invariant).

    - ``ascii_fold=True`` (default): maps Turkish and non-decomposing Latin letters
      (``ø/ł/ß/æ/œ``) to ASCII and strips accents for search and cross-locale comparison.
    - ``ascii_fold=False``: locale-aware lowercase (``İ -> i``; Turkish ``I -> ı`` while
      preserving mixed-case non-Turkish words such as ``Ioannidis -> ioannidis``).
    """
    if not text:
        return ""
    nfc = unicodedata.normalize("NFC", text).replace("i\u0307", "i")
    if ascii_fold:
        mapped = nfc.translate(_TR_ASCII_MAP)
        decomposed = unicodedata.normalize("NFKD", mapped)
        stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
        return stripped.lower()
    if locale.lower().startswith("en"):
        lowered = nfc.replace("İ", "i").lower()
    elif "I" not in nfc:
        lowered = nfc.replace("İ", "i").lower()
    else:
        lowered = _WORD_ALPHA_RE.sub(lambda m: _lower_word_tr(m.group(0)), nfc)
        lowered = lowered.replace("İ", "i").lower()
    return unicodedata.normalize("NFC", lowered)


def norm_words(text: str | None) -> str:
    """Normalize text into ASCII-folded alphanumeric tokens separated by single spaces."""
    if not text:
        return ""
    cleaned = _HTML_TAG_RE.sub(" ", text)
    folded = fold_tr(cleaned, ascii_fold=True)
    return re.sub(r"[^a-z0-9]+", " ", folded).strip()


def text_similarity(a: str | None, b: str | None) -> float:
    """Compute Turkish-aware normalized similarity in [0.0, 1.0]."""
    na, nb = norm_words(a), norm_words(b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    short, long_ = (na, nb) if len(na) <= len(nb) else (nb, na)
    if len(short) >= 30 and short in long_:
        return 0.95
    return difflib.SequenceMatcher(None, na, nb).ratio()


def normalize_doi(doi: str | None) -> str | None:
    """Normalize a DOI by stripping resolver URLs, prefixes, queries, and unbalanced punctuation."""
    if not doi:
        return None
    cleaned = doi.strip().strip("<>\"' ")
    was_url = bool(re.match(r"^https?://", cleaned, re.IGNORECASE))
    cleaned = _DOI_PREFIX_RE.sub("", cleaned).strip()
    if was_url:
        cleaned = cleaned.split("?", 1)[0].split("#", 1)[0]
    else:
        cleaned = _DOI_QUERY_RE.sub("", cleaned)
    if "%" in cleaned:
        cleaned = urllib.parse.unquote(cleaned)
    cleaned = cleaned.strip()
    while cleaned:
        if cleaned[-1] in ".,;":
            cleaned = cleaned[:-1]
        elif cleaned[-1] == ")" and cleaned.count(")") > cleaned.count("("):
            cleaned = cleaned[:-1]
        elif cleaned[-1] == "]" and cleaned.count("]") > cleaned.count("["):
            cleaned = cleaned[:-1]
        else:
            break
    cleaned = cleaned.strip()
    if not cleaned:
        return None
    return cleaned.lower()


def _last_vowel(word: str) -> str | None:
    for ch in reversed(word):
        if ch in _ALL_VOWELS:
            return ch
    return None


def _tr_harmony_ok(stem: str, suffix_vowel: str, *, ascii_mode: bool) -> bool:
    lv = _last_vowel(stem)
    if lv is None:
        return False
    if ascii_mode:
        # In pure-ASCII typed Turkish, 'i' may stand for 'ı' or 'i', and 'u' for 'u' or 'ü'.
        if suffix_vowel in {"i", "u"}:
            return True
        if lv in {"i", "o", "u"}:
            return True
    if suffix_vowel in _TR_BACK_VOWELS:
        return lv in _TR_BACK_VOWELS
    return lv in _TR_FRONT_VOWELS


def _stem_turkish(word: str, *, ascii_mode: bool = False) -> tuple[str, bool]:
    """Deterministic Turkish inflectional/derivational stemmer + consonant-lenition normalizer."""
    stem = word
    changed = False
    stripped_vowel_suffix = False

    def _can_trim(cand: str, min_len: int = 3) -> bool:
        return len(cand) >= min_len and any(ch in _ALL_VOWELS for ch in cand)

    # Layer 1: Relative -daki/-deki/-taki/-teki and copula -dır/-tır
    for suf, v, voiceless in (
        ("daki", "a", False),
        ("deki", "e", False),
        ("taki", "a", True),
        ("teki", "e", True),
        ("dır", "ı", False),
        ("dir", "i", False),
        ("dur", "u", False),
        ("dür", "ü", False),
        ("tır", "ı", True),
        ("tir", "i", True),
        ("tur", "u", True),
        ("tür", "ü", True),
    ):
        if stem.endswith(suf):
            cand = stem[: -len(suf)]
            if _can_trim(cand) and _tr_harmony_ok(cand, v, ascii_mode=ascii_mode):
                if (voiceless and cand[-1] in _TR_VOICELESS) or (
                    not voiceless and cand[-1] not in _TR_VOICELESS
                ):
                    stem = cand
                    changed = True
                    break

    # Layer 2: Case suffixes (buffer-n, locative, ablative, instrumental, genitive-n)
    for suf, v, mode in (
        ("ndan", "a", "vowel"),
        ("nden", "e", "vowel"),
        ("nda", "a", "vowel"),
        ("nde", "e", "vowel"),
        ("yla", "a", "vowel"),
        ("yle", "e", "vowel"),
        ("nın", "ı", "vowel"),
        ("nin", "i", "vowel"),
        ("nun", "u", "vowel"),
        ("nün", "ü", "vowel"),
        ("dan", "a", "voiced"),
        ("den", "e", "voiced"),
        ("tan", "a", "voiceless"),
        ("ten", "e", "voiceless"),
        ("da", "a", "voiced"),
        ("de", "e", "voiced"),
        ("ta", "a", "voiceless"),
        ("te", "e", "voiceless"),
    ):
        if stem.endswith(suf):
            cand = stem[: -len(suf)]
            if not _can_trim(cand):
                continue
            if mode == "vowel" and cand[-1] not in _ALL_VOWELS:
                continue
            if mode == "voiceless" and cand[-1] not in _TR_VOICELESS:
                continue
            if mode == "voiced" and cand[-1] in _TR_VOICELESS:
                continue
            if _tr_harmony_ok(cand, v, ascii_mode=ascii_mode):
                stem = cand
                changed = True
                break

    # Layer 3: Verbal/infinitive and common derivational/adjectival suffixes
    for suf, v in (
        ("mak", "a"),
        ("mek", "e"),
        ("yor", "a"),
        ("mış", "ı"),
        ("miş", "i"),
        ("muş", "u"),
        ("müş", "ü"),
        ("sız", "ı"),
        ("siz", "i"),
        ("suz", "u"),
        ("süz", "ü"),
        ("lı", "ı"),
        ("li", "i"),
        ("lu", "u"),
        ("lü", "ü"),
    ):
        if stem.endswith(suf):
            cand = stem[: -len(suf)]
            if _can_trim(cand, 4 if len(suf) == 2 else 3):
                if suf == "yor" or _tr_harmony_ok(cand, v, ascii_mode=ascii_mode):
                    stem = cand
                    changed = True
                    break

    # Layer 4: Possessive / accusative / genitive (consonant-final vs buffer-s/y)
    for suf, v, needs_vowel in (
        ("sı", "ı", True),
        ("si", "i", True),
        ("su", "u", True),
        ("sü", "ü", True),
        ("yı", "ı", True),
        ("yi", "i", True),
        ("yu", "u", True),
        ("yü", "ü", True),
        ("ın", "ı", False),
        ("in", "i", False),
        ("un", "u", False),
        ("ün", "ü", False),
        ("ı", "ı", False),
        ("i", "i", False),
        ("u", "u", False),
        ("ü", "ü", False),
    ):
        if stem.endswith(suf):
            cand = stem[: -len(suf)]
            min_len = 4 if (ascii_mode and len(suf) == 1) else 3
            if not _can_trim(cand, min_len=min_len):
                continue
            if needs_vowel:
                if cand[-1] not in _ALL_VOWELS:
                    continue
            else:
                if cand[-1] in _ALL_VOWELS:
                    continue
            if _tr_harmony_ok(cand, v, ascii_mode=ascii_mode):
                stem = cand
                changed = True
                if not needs_vowel:
                    stripped_vowel_suffix = True
                break

    # Layer 5: Plural -lar / -ler (may precede possessive/case like çalışmalarında -> calismalar)
    for suf, v in (("lar", "a"), ("ler", "e")):
        if stem.endswith(suf):
            cand = stem[: -len(suf)]
            if _can_trim(cand) and _tr_harmony_ok(cand, v, ascii_mode=ascii_mode):
                stem = cand
                changed = True
                break

    # Consonant softening (ünsüz yumuşaması) restoration after vowel-initial suffix stripping
    if len(stem) >= 4:
        if stem.endswith("ğ"):
            stem = stem[:-1] + "k"
            changed = True
        elif stripped_vowel_suffix:
            if (
                ascii_mode
                and stem.endswith("g")
                and stem[-2] in _ALL_VOWELS
                and not stem.endswith(_TR_KEEP_FINAL_G_SUFFIXES)
            ):
                stem = stem[:-1] + "k"
            elif stem.endswith("b") and stem[-2] in _ALL_VOWELS:
                stem = stem[:-1] + "p"
            elif stem.endswith("d") and stem[-2] in (_ALL_VOWELS | frozenset("rn")):
                stem = stem[:-1] + "t"

    return stem, changed


def _stem_english(word: str) -> tuple[str, bool]:
    """Deterministic Porter-lite English academic stemmer (zero external dependencies)."""
    stem = word
    changed = False

    def _has_vowel(s: str) -> bool:
        return any(ch in _EN_VOWELS for ch in s)

    # Step 1a: Plurals
    if stem.endswith("sses") and len(stem) > 5:
        stem = stem[:-2]
        changed = True
    elif stem.endswith("ies") and len(stem) > 4:
        stem = stem[:-3] + "y"
        changed = True
    elif stem.endswith(("ches", "shes", "xes", "zes")) and len(stem) > 5:
        stem = stem[:-2]
        changed = True
    elif (
        stem.endswith("s")
        and not stem.endswith(("ss", "us", "is", "as"))
        and len(stem) >= 5
        and _has_vowel(stem[:-1])
    ):
        stem = stem[:-1]
        changed = True

    # Step 1b: Past & progressive (-ied, -ing, -ed)
    if stem.endswith("ied") and len(stem) > 4:
        stem = stem[:-3] + "y"
        changed = True
    elif stem.endswith("ing") and len(stem) >= 6 and _has_vowel(stem[:-3]):
        cand = stem[:-3]
        if len(cand) >= 4 and cand[-1] == cand[-2] and cand[-1] in _EN_DOUBLE_CONSONANTS:
            cand = cand[:-1]
        stem = cand
        changed = True
    elif stem.endswith("ed") and len(stem) >= 5 and _has_vowel(stem[:-2]):
        cand = stem[:-2]
        if len(cand) >= 4 and cand[-1] == cand[-2] and cand[-1] in _EN_DOUBLE_CONSONANTS:
            cand = cand[:-1]
        stem = cand
        changed = True

    # Step 2: Common English academic derivational suffixes
    if stem.endswith("ically") and len(stem) >= 9:
        stem = stem[:-6]
        changed = True
    elif stem.endswith(("ation", "ition", "ution")) and len(stem) >= 8:
        stem = stem[:-3]  # evaluation -> evaluat, validation -> validat, execution -> execut
        changed = True
    elif stem.endswith(("ization", "isation")) and len(stem) >= 10:
        stem = stem[:-5]
        changed = True
    elif stem.endswith("ical") and len(stem) >= 7:
        stem = stem[:-4]
        changed = True
    elif stem.endswith("ic") and len(stem) >= 7 and _has_vowel(stem[:-2]):
        stem = stem[:-2]
        changed = True
    else:
        for suf in ("ment", "ness", "able", "ible", "tion", "sion", "ous", "ive", "ful", "less"):
            if stem.endswith(suf) and len(stem) - len(suf) >= 4 and _has_vowel(stem[: -len(suf)]):
                stem = stem[: -len(suf)]
                changed = True
                break
        if not changed and stem.endswith("ly") and len(stem) >= 6 and _has_vowel(stem[:-2]):
            stem = stem[:-2]
            changed = True

    # Step 3: Align silent final '-e' on common academic verbs (evaluate/include/compare/measure)
    if (
        len(stem) >= 6
        and stem.endswith(("ate", "ide", "ude", "ute", "ize", "ise", "are", "ore", "ure"))
        and _has_vowel(stem[:-1])
    ):
        stem = stem[:-1]
        changed = True

    return stem, changed


def stem_tr_en(token: str) -> str:
    """Zero-dependency pure-Python bilingual (Turkish + English) stemmer for FTS5 search.

    - Preserves tokens shorter than 4 characters and tokens containing digits/punctuation.
    - Strips Turkish inflectional/derivational suffix chains respecting vowel harmony and
      consonant assimilation, and normalizes stem-final consonant softening (``ğ/g->k``,
      ``b->p``, ``d->t``; ``ç/c->c`` via ASCII folding).
    - Applies Porter-lite English suffix stripping for English academic terms.
    """
    raw = token.strip()
    if not raw:
        return ""
    folded = fold_tr(raw, ascii_fold=True)
    if len(folded) < 4 or not folded.isalpha():
        return folded

    nfc = fold_tr(raw, ascii_fold=False)
    has_tr_chars = any(ch in _TR_LOWER_SPECIFIC_CHARS for ch in nfc)
    has_en_only = any(ch in "wxq" for ch in folded)

    if has_tr_chars:
        stemmed, _ = _stem_turkish(nfc, ascii_mode=False)
        return fold_tr(stemmed, ascii_fold=True)

    if has_en_only:
        stemmed, _ = _stem_english(folded)
        return stemmed

    en_stem, en_changed = _stem_english(folded)
    if en_changed:
        return en_stem

    tr_stem, _ = _stem_turkish(folded, ascii_mode=True)
    return fold_tr(tr_stem, ascii_fold=True)


def _match_fence_open(line: str) -> tuple[str, int] | None:
    fm = _FENCE_OPEN_RE.match(line)
    if not fm:
        return None
    marker, info = fm.group(1), fm.group(2)
    # Per CommonMark spec, info string on a backtick fence cannot contain backticks.
    if marker[0] == "`" and "`" in info:
        return None
    # Guard against single-line inline tilde delimiters (e.g. "~~~x~~~").
    if marker[0] == "~" and "~" in info.strip():
        return None
    return marker[0], len(marker)


def _is_fence_close(line: str, fence_char: str, fence_len: int) -> bool:
    cm = _FENCE_CLOSE_RE.match(line)
    if not cm:
        return False
    marker = cm.group(1)
    return marker[0] == fence_char and len(marker) >= fence_len


def strip_fenced_blocks(
    text: str,
    *,
    preserve_newlines: bool = True,
    preserve_offsets: bool = False,
) -> str:
    """Strip CommonMark fenced code blocks (```` ``` ```` / ``~~~``).

    - ``preserve_offsets=True`` replaces every non-newline character inside fenced blocks
      (including opening/closing fence lines) with spaces, keeping exact 1-based line
      numbers, original line endings, and character offsets (``len(out) == len(text)``).
    - ``preserve_newlines=True`` (default when ``preserve_offsets=False``) collapses fenced
      lines to empty lines so 1-based line numbers remain aligned.
    """
    if not text:
        return ""
    if preserve_offsets:
        out_offsets: list[str] = []
        in_fence = False
        fence_char = ""
        fence_len = 0
        pos = 0
        n = len(text)
        while pos < n:
            nl = text.find("\n", pos)
            if nl == -1:
                raw_line = text[pos:]
                pos = n
            else:
                raw_line = text[pos : nl + 1]
                pos = nl + 1
            if raw_line.endswith("\r\n"):
                body, ending = raw_line[:-2], "\r\n"
            elif raw_line.endswith("\n"):
                body, ending = raw_line[:-1], "\n"
            else:
                body, ending = raw_line, ""
            if not in_fence:
                opened = _match_fence_open(body)
                if opened is not None:
                    in_fence = True
                    fence_char, fence_len = opened
                    out_offsets.append((" " * len(body)) + ending)
                    continue
                out_offsets.append(raw_line)
            else:
                if _is_fence_close(body, fence_char, fence_len):
                    in_fence = False
                    fence_char = ""
                    fence_len = 0
                out_offsets.append((" " * len(body)) + ending)
        return "".join(out_offsets)

    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    out: list[str] = []
    in_fence = False
    fence_char = ""
    fence_len = 0

    for line in normalized.splitlines(keepends=True):
        body = line[:-1] if line.endswith("\n") else line
        ending = "\n" if line.endswith("\n") else ""
        if not in_fence:
            opened = _match_fence_open(body)
            if opened is not None:
                in_fence = True
                fence_char, fence_len = opened
                if preserve_newlines:
                    out.append(ending)
                continue
            out.append(line)
        else:
            if _is_fence_close(body, fence_char, fence_len):
                in_fence = False
                fence_char = ""
                fence_len = 0
            if preserve_newlines:
                out.append(ending)

    return "".join(out)


def _is_protected_manuscript_path(path: Path) -> bool:
    name = path.name.lower()
    if name in _PROTECTED_MANUSCRIPT_NAMES:
        return True
    return any(part.lower() in _PROTECTED_MANUSCRIPT_DIRS for part in path.parts[:-1])


def is_generated_report(
    path: Path | str,
    text: str | None = None,
    *,
    explicit: bool = False,
    allow_marker: bool = True,
) -> bool:
    """Return True if ``path`` is a machine-generated system report (living-watch/ai-disclosure)."""
    target = Path(path)
    name = target.name.lower()
    if name in GENERATED_REPORT_FILENAMES:
        return True
    if name.endswith(".md") and name.startswith(GENERATED_REPORT_PREFIXES):
        return True
    if explicit or not allow_marker or _is_protected_manuscript_path(target):
        return False
    if text is None:
        try:
            with target.open("rb") as fh:
                head = fh.read(256).decode("utf-8-sig", errors="ignore")
        except OSError:
            return False
    else:
        head = text.lstrip("\ufeff")[:256]
    return head.lstrip().startswith(GENERATED_REPORT_MARKER)


def parse_markdown_sections(md: str, *, max_level: int = 3) -> dict[str, str]:
    """Split Markdown into an ordered mapping of heading title -> section body.

    Ignores ATX-like lines inside fenced code blocks (```` ``` ```` or ``~~~``) using
    CommonMark fence rules, and merges duplicate heading titles non-destructively.
    """
    if max_level < 1:
        raise ValueError(f"max_level must be >= 1, got {max_level}")
    text = md.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    heading_re = re.compile(rf"^#{{1,{max_level}}}\s+(.+?)\s*#*\s*$")

    sections: dict[str, str] = {}
    current: str | None = None
    in_fence = False
    fence_char = ""
    fence_len = 0

    for line in text.splitlines():
        if not in_fence:
            opened = _match_fence_open(line)
            if opened is not None:
                in_fence = True
                fence_char, fence_len = opened
                if current is not None:
                    sections[current] += line + "\n"
                continue
        else:
            if _is_fence_close(line, fence_char, fence_len):
                in_fence = False
                fence_char = ""
                fence_len = 0
            if current is not None:
                sections[current] += line + "\n"
            continue

        hm = heading_re.match(line)
        if hm:
            current = hm.group(1).strip()
            if current in sections:
                if sections[current].strip():
                    sections[current] = sections[current].rstrip("\n") + "\n\n"
            else:
                sections[current] = ""
            continue

        if current is not None:
            sections[current] += line + "\n"

    return sections


def section_key(title: str) -> str:
    """Extract normalized section key ('1.1. Konu' -> '1.1', 'Özet' -> 'özet')."""
    stripped = title.strip()
    m = re.match(r"^(\d+(?:\.\d+)*)\.?(?:\s|$)", stripped)
    if m:
        return m.group(1)
    return fold_tr(stripped, ascii_fold=False)


def strip_markdown(md: str) -> str:
    """Strip Markdown formatting for clean word/character counting."""
    text = md.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
    text = re.sub(r"^>\s*\[!\w+\]\s*$", "", text, flags=re.MULTILINE)
    text = re.sub(r"^\s*>\s?", "", text, flags=re.MULTILINE)
    text = re.sub(r"[*_`#]", "", text)
    text = re.sub(r"^\s*\|?\s*:?-{3,}:?.*$", "", text, flags=re.MULTILINE)
    text = text.replace("|", " ")
    return re.sub(r"[ \t]+", " ", text).strip()


def _split_pipe_row(line: str) -> list[str]:
    stripped = line.strip()
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|") and not stripped.endswith(r"\|"):
        stripped = stripped[:-1]
    parts = re.split(r"(?<!\\)\|", stripped)
    return [p.replace(r"\|", "|").strip() for p in parts]


def parse_pipe_tables(md: str) -> list[list[dict[str, str]]]:
    """Parse Markdown pipe tables into a list of tables (each a list of row dicts)."""
    text = md.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    lines = text.splitlines()
    tables: list[list[dict[str, str]]] = []

    in_fence = False
    fence_char = ""
    fence_len = 0
    i = 0
    n = len(lines)

    while i < n:
        line = lines[i]
        if not in_fence:
            opened = _match_fence_open(line)
            if opened is not None:
                in_fence = True
                fence_char, fence_len = opened
                i += 1
                continue
        else:
            if _is_fence_close(line, fence_char, fence_len):
                in_fence = False
                fence_char = ""
                fence_len = 0
            i += 1
            continue

        if (
            "|" in line
            and i + 1 < n
            and (_TABLE_SEP_RE.match(lines[i + 1]) or _SINGLE_COL_SEP_RE.match(lines[i + 1]))
        ):
            headers = _split_pipe_row(line)
            i += 2
            rows: list[dict[str, str]] = []
            while (
                i < n
                and "|" in lines[i]
                and lines[i].strip()
                and _match_fence_open(lines[i]) is None
            ):
                cells = _split_pipe_row(lines[i])
                row_dict: dict[str, str] = {}
                for idx, header in enumerate(headers):
                    key = header or f"col_{idx}"
                    row_dict[key] = cells[idx] if idx < len(cells) else ""
                rows.append(row_dict)
                i += 1
            tables.append(rows)
            continue

        i += 1

    return tables


def _build_alias_lookup(
    institution_aliases: dict[str, str] | dict[str, list[str]] | None,
) -> dict[str, str]:
    if not institution_aliases:
        return {}
    lookup: dict[str, str] = {}
    for key, value in institution_aliases.items():
        if isinstance(value, str):
            lookup[fold_tr(key, ascii_fold=False)] = fold_tr(value, ascii_fold=False)
        else:
            canonical = fold_tr(key, ascii_fold=False)
            lookup[canonical] = canonical
            for alias in value:
                lookup[fold_tr(alias, ascii_fold=False)] = canonical
    return lookup


def _tr_ci_pattern(folded_phrase: str) -> str:
    parts: list[str] = []
    for ch in folded_phrase:
        if ch in _TR_CASE_CLASSES:
            parts.append(_TR_CASE_CLASSES[ch])
        elif ch.isspace():
            parts.append(r"\s+")
        elif ch.isalpha():
            up = ch.upper()
            if up != ch and len(up) == 1:
                parts.append(f"[{re.escape(ch)}{re.escape(up)}]")
            else:
                parts.append(re.escape(ch))
        else:
            parts.append(re.escape(ch))
    return "".join(parts)


def extract_citations(
    text: str,
    institution_aliases: dict[str, str] | dict[str, list[str]] | None = None,
) -> set[tuple[str, str]]:
    """Extract normalized ``(author_or_institution_key, year)`` citation pairs from text.

    Supports Turkish possessive/case suffixes, multi-word institution names, ``vd.`` /
    ``ve diğ.`` / ``ve ark.`` / ``et al.``, nobiliary particles (``van der Waals``,
    ``De Vries``), two-author forms, multi-year citations (``(Yılmaz, 2020, 2021)``),
    statutes (``6698 sayılı Kanun (2016)``), and Turkish-safe institution alias mapping.
    """
    nfc_text = unicodedata.normalize("NFC", text)
    aliases = _build_alias_lookup(institution_aliases)
    cited: set[tuple[str, str]] = set()
    covered: list[tuple[int, int]] = []

    def resolve_key(raw_phrase: str) -> str:
        stripped = re.sub(r"\s+", " ", raw_phrase).strip()
        full_folded = fold_tr(stripped, ascii_fold=False)
        if full_folded in aliases:
            return aliases[full_folded]
        cleaned = _AUTHOR_TRAILING_NOISE_RE.sub("", stripped).strip()
        cleaned = re.sub(rf"{_TR_SUFFIX}$", "", cleaned).strip()
        cleaned_folded = fold_tr(cleaned, ascii_fold=False)
        if cleaned_folded in aliases:
            return aliases[cleaned_folded]
        nob = _FOLDED_NOBILIARY_PREFIX_RE.match(cleaned_folded)
        if nob:
            particle = re.sub(r"\s+", " ", nob.group(1).strip())
            surname = re.sub(rf"{_TR_SUFFIX}$", "", nob.group(2))
            compound = f"{particle} {surname}"
            return aliases.get(compound, compound)
        first_word = cleaned_folded.split()[0] if cleaned_folded.split() else full_folded
        first_word = re.sub(rf"{_TR_SUFFIX}$", "", first_word)
        return aliases.get(first_word, first_word)

    # 1. Parenthetical citation groups: "(Author, 2020, 2021; Org Name, 2018)"
    for group in re.finditer(r"\(([^()]+)\)", nfc_text):
        inner = group.group(1)
        if not _YEAR_SINGLE_RE.search(inner):
            continue
        offset = group.start(1)
        for part in inner.split(";"):
            part_clean = _PAREN_LEAD_PREFIX_RE.sub("", part.strip())
            pm = _PAREN_PART_RE.match(part_clean)
            if pm:
                phrase = pm.group(1).strip()
                years = _YEAR_SINGLE_RE.findall(pm.group(2))
                phrase_folded = fold_tr(phrase, ascii_fold=False)
                is_known_alias = phrase_folded in aliases
                first_tok = phrase.split()[0] if phrase.split() else ""
                first_folded = fold_tr(
                    re.sub(rf"{_TR_SUFFIX}$", "", first_tok), ascii_fold=False
                )
                is_nobiliary = _PAREN_NOBILIARY_CASE_RE.match(phrase) is not None
                if (
                    years
                    and first_folded not in _NOT_AUTHORS
                    and (
                        is_known_alias
                        or is_nobiliary
                        or (first_tok[:1].isupper() and first_tok[:1].isalpha())
                    )
                ):
                    key = resolve_key(phrase)
                    if key not in _NOT_AUTHORS:
                        for yr in years:
                            cited.add((key, yr))
                        covered.append((offset, offset + len(part)))
            offset += len(part) + 1

    # 2. Narrative Turkish-safe multi-word institution alias citations: "Org Name (2024)"
    if aliases:
        sorted_aliases = sorted(
            (a for a in aliases if a),
            key=len,
            reverse=True,
        )
        if sorted_aliases:
            alias_alt = "|".join(_tr_ci_pattern(a) for a in sorted_aliases)
            alias_cite_re = re.compile(
                rf"(?<!\w)({alias_alt}){_TR_SUFFIX}"
                rf"\s*\(\s*({_YEAR_PAT}(?:\s*,\s*{_YEAR_PAT})*)\s*\)"
            )
            for m in alias_cite_re.finditer(nfc_text):
                if any(a <= m.start() < b for a, b in covered):
                    continue
                canonical = aliases.get(fold_tr(m.group(1), ascii_fold=False))
                if canonical and canonical not in _NOT_AUTHORS:
                    for yr in _YEAR_SINGLE_RE.findall(m.group(2)):
                        cited.add((canonical, yr))
                    covered.append((m.start(), m.end()))

    # 3. Narrative inline citations requiring parenthesized year(s): "Yılmaz'ın (2020, 2021)"
    for m in _INLINE_CITE_RE.finditer(nfc_text):
        if any(a <= m.start() < b for a, b in covered):
            continue
        author = re.sub(r"\s+", " ", fold_tr(m.group(1), ascii_fold=False)).strip()
        if author not in _NOT_AUTHORS:
            resolved = aliases.get(author, author)
            for yr in _YEAR_SINGLE_RE.findall(m.group(2)):
                cited.add((resolved, yr))

    # 4. Turkish statute citations: "6698 sayılı Kanun (2016)"
    for m in _STATUTE_CITE_RE.finditer(nfc_text):
        cited.add((m.group(1), m.group(2)))

    return cited
