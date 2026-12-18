"""Canonical multilingual/Turkish text folding, DOI normalization, Markdown & citation ops."""

from __future__ import annotations

import difflib
import re
import unicodedata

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
    }
)

_DOI_PREFIX_RE = re.compile(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", re.IGNORECASE)
_FENCE_OPEN_RE = re.compile(r"^\s*(`{3,}|~{3,})(.*)$")
_FENCE_CLOSE_RE = re.compile(r"^\s*(`{3,}|~{3,})[ \t]*$")
_TABLE_SEP_RE = re.compile(r"^\s*\|?(?:\s*:?-{3,}:?\s*\|)+\s*:?-{3,}:?\s*\|?\s*$")
_SINGLE_COL_SEP_RE = re.compile(r"^\s*\|\s*:?-{3,}:?\s*\|\s*$")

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
    rf"(?:\s+(?:vd\.{_TR_SUFFIX}|et\s+al\.{_TR_SUFFIX}|(?:ve|and|&)\s+.*$))",
    re.IGNORECASE,
)

_INLINE_CITE_RE = re.compile(
    rf"([A-ZÇĞİÖŞÜ][\wçğıöşü-]+){_TR_SUFFIX}"
    rf"(?:\s+(?:vd\.{_TR_SUFFIX}|et\s+al\.{_TR_SUFFIX}|(?:ve|and|&)\s+[A-ZÇĞİÖŞÜ][\wçğıöşü-]+{_TR_SUFFIX}))?"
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


def fold_tr(text: str | None, *, ascii_fold: bool = True) -> str:
    """Fold Turkish dotted/dotless I and diacritics deterministically (NFC/NFD invariant).

    - ``ascii_fold=True`` (default): maps Turkish letters to ASCII and strips accents
      for search, fuzzy matching, and cross-locale comparison.
    - ``ascii_fold=False``: Turkish locale-aware lowercase (``İ -> i``, ``I -> ı``)
      preserving Turkish letters in NFC form.
    """
    if not text:
        return ""
    nfc = unicodedata.normalize("NFC", text).replace("i\u0307", "i")
    if ascii_fold:
        mapped = nfc.translate(_TR_ASCII_MAP)
        decomposed = unicodedata.normalize("NFKD", mapped)
        stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
        return stripped.lower()
    lowered = nfc.replace("İ", "i").replace("I", "ı").lower()
    return unicodedata.normalize("NFC", lowered)


def norm_words(text: str | None) -> str:
    """Normalize text into ASCII-folded alphanumeric tokens separated by single spaces."""
    if not text:
        return ""
    cleaned = re.sub(r"<[^>]+>", " ", text)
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
    """Normalize a DOI by stripping resolver URLs, prefixes, spaces, and trailing punctuation."""
    if not doi:
        return None
    cleaned = doi.strip().strip("<>\"' ")
    cleaned = _DOI_PREFIX_RE.sub("", cleaned).strip()
    cleaned = cleaned.rstrip(".,;)")
    if not cleaned:
        return None
    return cleaned.lower()


def _match_fence_open(line: str) -> tuple[str, int] | None:
    fm = _FENCE_OPEN_RE.match(line)
    if not fm:
        return None
    marker, info = fm.group(1), fm.group(2)
    # Per CommonMark spec, info string on a backtick fence cannot contain backticks.
    if marker[0] == "`" and "`" in info:
        return None
    return marker[0], len(marker)


def _is_fence_close(line: str, fence_char: str, fence_len: int) -> bool:
    cm = _FENCE_CLOSE_RE.match(line)
    if not cm:
        return False
    marker = cm.group(1)
    return marker[0] == fence_char and len(marker) >= fence_len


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
    ``et al.``, two-author forms, multi-year citations (``(Yılmaz, 2020, 2021)``),
    statutes (``6698 sayılı Kanun (2016)``), and Turkish-safe institution alias mapping
    (accepts both ``{alias: canonical}`` and ``{canonical: [aliases]}``).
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
        first_word = cleaned_folded.split()[0] if cleaned_folded.split() else full_folded
        first_word = re.sub(rf"{_TR_SUFFIX}$", "", first_word)
        return aliases.get(first_word, first_word)

    # 1. Parenthetical citation groups: "(Author, 2020, 2021; Org Name, 2018)"
    for group in re.finditer(rf"\(([^()]*?{_YEAR_PAT}[^()]*)\)", nfc_text):
        offset = group.start(1)
        for part in group.group(1).split(";"):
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
                if (
                    years
                    and first_folded not in _NOT_AUTHORS
                    and (is_known_alias or (first_tok[:1].isupper() and first_tok[:1].isalpha()))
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
        author = fold_tr(m.group(1), ascii_fold=False)
        if author not in _NOT_AUTHORS:
            resolved = aliases.get(author, author)
            for yr in _YEAR_SINGLE_RE.findall(m.group(2)):
                cited.add((resolved, yr))

    # 4. Turkish statute citations: "6698 sayılı Kanun (2016)"
    for m in _STATUTE_CITE_RE.finditer(nfc_text):
        cited.add((m.group(1), m.group(2)))

    return cited
