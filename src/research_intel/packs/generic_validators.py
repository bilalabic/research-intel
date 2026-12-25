"""Reusable declarative Domain Pack validators (Phase 2A: PRISMA, IMRaD, Thesis, Grant).

All four public entry points match ``research_intel.packs.runner.validate_active_pack``'s
exact callable contract::

    validator(ws, *, stage=None, strict=False, packs_dir=None) -> dict[str, Any]

Every rule threshold, section alias, style profile, and arithmetic invariant is loaded
declaratively from the active pack's ``rules/*.json`` so adding or switching packs
requires zero edits to the core engine.
"""

from __future__ import annotations

import math
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from research_intel.core.io_utils import read_text_utf8
from research_intel.core.security import resolve_safe_path
from research_intel.core.text import (
    extract_citations,
    fold_tr,
    norm_words,
    normalize_doi,
    parse_markdown_sections,
    parse_pipe_tables,
    strip_markdown,
)
from research_intel.core.workspace import Workspace
from research_intel.packs.registry import load_pack_rules, pack_root
from research_intel.schemas.catalog import SourceCatalog, SourceRecord

DEFAULT_PLACEHOLDER_PATTERNS: tuple[str, ...] = (
    r"\bTODO\b",
    r"\bXXX\b",
    r"\bTBD\b",
    r"\?\?\?",
    r"\[KAYNAK",
    r"\[DOĞRULANMADI",
    r"\[ATIF",
    r"\[CITATION",
    r"\[CITE",
    r"\[UNVERIFIED",
    r"\[INSERT\b",
    r"Lorem ipsum",
    r"\[\[[A-Z0-9_ -]+\]\]",
)

_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", flags=re.DOTALL)
_MD_IMAGE_RE = re.compile(r"!\[[^\]\n]*\]\([^)\n]+\)")
_RELATIVE_LINK_RE = re.compile(r"(?<!!)\[[^\]\n]*\]\((?!https?://|mailto:|#)[^)\n]+\)")
_INLINE_CODE_RE = re.compile(r"(`+)(?!`)(.+?)(?<!`)\1")
_ISO_YM_RE = re.compile(r"\b((?:19|20)\d{2})[-/.](0?[1-9]|1[0-2])(?:[-/.]\d{1,2})?\b")
_YEAR_4DIGIT_RE = re.compile(r"\b(?:19|20)\d{2}\b")
_HEADING_PREFIX_RE = re.compile(
    r"^(?:(?:chapter|section|part|bolum|kisim)\s+[0-9ivxlcdm]+[\s.:;-]*|\d+(?:\.\d+)*\.?\s+)",
    flags=re.IGNORECASE,
)
_BRACKET_NUMERIC_CITE_RE = re.compile(
    r"(?<!\!)\[(\d+(?:\s*[-–—]\s*\d+)?(?:\s*,\s*\d+(?:\s*[-–—]\s*\d+)?)*)\](?!\s*[:(])"
)
_IEEE_RANGE_CITE_RE = re.compile(r"\[(\d+)\]\s*[-–—]\s*\[(\d+)\]")
_PAREN_NUMERIC_CITE_RE = re.compile(
    r"\((\d{1,3}(?:\s*[-–—]\s*\d{1,3})?(?:\s*,\s*\d{1,3}(?:\s*[-–—]\s*\d{1,3})?)*)\)"
)
_VANCOUVER_NON_CITE_PREFIX_RE = re.compile(
    r"(?:"
    r"\b(?:ages?|aged|yas\w*|years?|yil\w*|months?|ay|aylar\w*|weeks?|hafta\w*|"
    r"days?|gun\w*|hours?|saat\w*|minutes?|dakika\w*|seconds?|saniye\w*|"
    r"groups?|grup\w*|cohorts?|kohort\w*|clusters?|kume\w*|arms?|kol\w*|"
    r"sites?|samples?|orneklem\w*|scores?|puan\w*|scales?|olcek\w*|"
    r"ranges?|aralik\w*|items?|madde\w*|questions?|soru\w*|trials?|"
    r"sessions?|steps?|adim\w*|phases?|stages?|asama\w*|levels?|duzey\w*|"
    r"grades?|sinif\w*|tables?|tablo\w*|figures?|figs?\.?|sekil\w*|"
    r"eqs?\.?|equations?|denklem\w*|sections?|bolum\w*|chapters?|appendix|ek|"
    r"cases?|olgu\w*|patients?|hasta\w*|subjects?|katilimci\w*|models?|"
    r"percent(?:age|ile)?s?|yuzde\w*|iqr|ci|sd|ss|mean|ortalama|median|ortanca|"
    r"min|max|n|k|df|accuracy|rate|ratio|count|total|sum|size|number|sayi|toplam|oran|"
    r"of|at|to|from|is|was|were|by|per)"
    r"(?:\s+[A-Za-z0-9]{1,2})?"
    r"|[%=<>±~]"
    r"|\b\d+(?:\.\d+)?\s*(?:mg|kg|g|cm|mm|m|ms|s|hz|db|tl|usd|eur|gbp|%)?"
    r")\s*$",
    flags=re.IGNORECASE,
)
_VANCOUVER_LIST_PREFIX_RE = re.compile(
    r"(?:^|\n|[:;—–]\s*|,\s*|\b(?:and|or|ve|veya)\s+)$",
    flags=re.IGNORECASE,
)
_APA_PAREN_CITE_RE = re.compile(
    r"\([A-ZÇĞİÖŞÜ][A-Za-zÇĞİÖŞÜçğıöşü'-]+(?:\s+(?:et\s+al\.|vd\.|(?:and|ve|&)\s+[A-ZÇĞİÖŞÜ][A-Za-zÇĞİÖŞÜçğıöşü'-]+))?,\s*(?:18|19|20)\d{2}[a-z]?\)"
)
_REF_NUMBER_PREFIX_RE = re.compile(r"^\s*(?:\[(\d+)\]|(\d+)\.)\s+")
_FENCE_BLOCK_RE = re.compile(r"(```.*?```|~~~.*?~~~)", flags=re.DOTALL)
_FENCE_OPEN_RE = re.compile(r"^\s*(`{3,}|~{3,})(.*)$")
_FENCE_CLOSE_RE = re.compile(r"^\s*(`{3,}|~{3,})[ \t]*$")
_ATX_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
_SUMMARY_ROW_TOKENS: frozenset[str] = frozenset({"total", "toplam", "sum", "genel toplam"})
_NON_AUTHOR_STANDARD_KEYS: frozenset[str] = frozenset(
    {
        "prisma",
        "consort",
        "strobe",
        "spirit",
        "arrive",
        "cheers",
        "stard",
        "squire",
        "coreq",
        "horizon",
        "amstar",
        "moose",
        "care",
        "trend",
        "covid",
        "chapter",
        "bolum",
        "phase",
        "stage",
    }
)


def _get_nested(data: dict[str, Any], dotted: str, default: Any = None) -> Any:
    cur: Any = data
    for part in dotted.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return default
        cur = cur[part]
    return cur


def _strip_comments(text: str) -> str:
    return _HTML_COMMENT_RE.sub("", text)


def _strip_fences(text: str) -> str:
    return _FENCE_BLOCK_RE.sub("", text)


def _load_pack_rules_safe(
    ws: Workspace,
    pack_id: str,
    *,
    packs_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Load pack rules, gracefully resolving ``Workspace.init_workspace`` fallback paths."""
    requested_rules: str | None = None
    if ws.config_path.is_file():
        cfg = ws.load_config()
        requested_rules = cfg.active_pack.rules_file

    if requested_rules:
        root = pack_root(pack_id, packs_dir=packs_dir)
        candidate = resolve_safe_path(root, requested_rules)
        if candidate.is_file():
            return load_pack_rules(pack_id, requested_rules, packs_dir=packs_dir)
        # Workspace.init_workspace defaults unknown packs to rules/<pack_id>.json;
        # fall back transparently to pack.json's declared default_rules.
        if requested_rules == f"rules/{pack_id}.json":
            return load_pack_rules(pack_id, None, packs_dir=packs_dir)
        raise FileNotFoundError(
            f"Configured rules_file {requested_rules!r} not found in pack {pack_id!r}"
        )

    return load_pack_rules(pack_id, None, packs_dir=packs_dir)


def _locate_document(
    ws: Workspace,
    doc_keys: Sequence[str],
    candidates: Sequence[str],
) -> Path | None:
    """Locate a workspace Markdown deliverable safely via pack_config or default paths."""
    if ws.config_path.is_file():
        cfg = ws.load_config()
        docs = cfg.pack_config.get("documents")
        if isinstance(docs, dict):
            for key in doc_keys:
                raw = docs.get(key)
                if isinstance(raw, str) and raw.strip():
                    p = ws.safe_path(raw.strip())
                    if p.is_file():
                        return p
        single = cfg.pack_config.get("document")
        if isinstance(single, str) and single.strip():
            p = ws.safe_path(single.strip())
            if p.is_file():
                return p

    for rel in candidates:
        cand = ws.safe_path(rel)
        if cand.is_file():
            return cand
    return None


def _normalize_heading(heading: str) -> str:
    folded = fold_tr(heading, ascii_fold=True).strip()
    stripped = _HEADING_PREFIX_RE.sub("", folded).strip()
    return re.sub(r"\s+", " ", stripped)


def _find_section(
    secs: dict[str, str],
    aliases: Sequence[str],
    *,
    exclude_headings: set[str] | None = None,
) -> tuple[str, str] | None:
    """Match a Markdown section heading against bilingual TR/EN aliases."""
    norm_aliases = [re.sub(r"\s+", " ", fold_tr(a, ascii_fold=True).strip()) for a in aliases if a]
    excluded = exclude_headings or set()

    # Pass 1: exact normalized match
    for heading, body in secs.items():
        if heading in excluded:
            continue
        nh = _normalize_heading(heading)
        if nh in norm_aliases:
            return heading, body

    # Pass 2: prefix or word-bounded phrase match
    for heading, body in secs.items():
        if heading in excluded:
            continue
        nh = _normalize_heading(heading)
        for alias in norm_aliases:
            if not alias:
                continue
            if nh.startswith((alias + " ", alias + ":", alias + "/")):
                return heading, body
            if re.search(rf"(?<!\w){re.escape(alias)}(?!\w)", nh):
                return heading, body
    return None


def _clean_word_count(body: str) -> int:
    cleaned = strip_markdown(_strip_comments(body))
    return len(cleaned.split()) if cleaned else 0


def _clean_char_count(body: str) -> int:
    return len(strip_markdown(_strip_comments(body)))


def _parse_number(raw: str, *, locale: str | None = None) -> float | None:
    """Parse integer/decimal numbers cleanly across EN (1,200.50 / 1.500) and TR (1.200,50)."""
    if not raw:
        return None
    cleaned = re.sub(r"(?:TRY|USD|EUR|GBP|TL|\$|€|£)", "", raw, flags=re.IGNORECASE).strip()
    m = re.search(r"[-+]?\d[\d.,]*", cleaned)
    if not m:
        return None
    token = m.group(0).rstrip(".,")
    if not token:
        return None

    sign = ""
    if token[0] in "+-":
        sign, token = token[0], token[1:]

    norm_locale = (locale or "").strip().lower() or None

    if "," in token and "." in token:
        if token.rfind(",") > token.rfind("."):
            # Turkish / European style: 12.500,75
            token = token.replace(".", "").replace(",", ".")
        else:
            # US / UK style: 12,500.75
            token = token.replace(",", "")
    elif "," in token:
        if re.fullmatch(r"[1-9]\d{0,2}(?:,\d{3}){2,}", token):
            token = token.replace(",", "")
        elif re.fullmatch(r"[1-9]\d{0,2},\d{3}", token) and norm_locale != "tr":
            token = token.replace(",", "")
        else:
            token = token.replace(",", ".")
    elif "." in token:
        if re.fullmatch(r"[1-9]\d{0,2}(?:\.\d{3}){2,}", token):
            token = token.replace(".", "")
        elif re.fullmatch(r"[1-9]\d{0,2}\.\d{3}", token) and norm_locale == "tr":
            token = token.replace(".", "")

    try:
        return float(sign + token)
    except ValueError:
        return None


_MAX_CONFIG_REGEX_LEN = 256


def _compile_safe_config_regex(
    pattern: Any, errors: list[str], *, label: str
) -> re.Pattern[str] | None:
    """Safely compile a config regex with length bound and ``re.error`` guard (AUD-054)."""
    if not isinstance(pattern, str) or not pattern:
        errors.append(f"Invalid {label} regex pattern (expected non-empty string): {pattern!r}")
        return None
    if len(pattern) > _MAX_CONFIG_REGEX_LEN:
        errors.append(
            f"{label} regex pattern exceeds maximum length ({_MAX_CONFIG_REGEX_LEN} chars)."
        )
        return None
    try:
        return re.compile(pattern)
    except re.error as exc:
        errors.append(f"Invalid {label} regex pattern {pattern!r}: {exc}")
        return None


def _check_placeholders(
    md_text: str,
    rules: dict[str, Any],
    errors: list[str],
) -> list[str]:
    cleaned = _strip_fences(_strip_comments(md_text))
    patterns = tuple(rules.get("placeholders") or DEFAULT_PLACEHOLDER_PATTERNS)
    found: list[str] = []
    for pat in patterns:
        compiled = _compile_safe_config_regex(pat, errors, label="placeholder")
        if compiled is None:
            continue
        for match in compiled.finditer(cleaned):
            snippet = cleaned[max(0, match.start() - 12) : match.end() + 12].replace("\n", " ")
            found.append(snippet.strip())
            errors.append(f"Unresolved placeholder detected: '{snippet.strip()}'")
    return found


def _check_relative_links(md_text: str, errors: list[str]) -> list[str]:
    cleaned = _MD_IMAGE_RE.sub("", _strip_fences(_strip_comments(md_text)))
    hits: list[str] = []
    for match in _RELATIVE_LINK_RE.finditer(cleaned):
        hits.append(match.group(0))
        errors.append(f"Relative/local Markdown link forbidden in deliverable: {match.group(0)}")
    return hits


def _extract_reference_entries(ref_body: str) -> list[str]:
    cleaned = _strip_comments(ref_body)
    lines = [ln.strip() for ln in cleaned.splitlines() if ln.strip()]
    entries: list[str] = []
    for ln in lines:
        if ln.startswith("|") or re.match(r"^[-*_]{3,}$", ln):
            continue
        stripped = re.sub(r"^(?:[-*•]\s+)", "", ln).strip()
        if stripped:
            entries.append(stripped)
    return entries


def _entry_author_year(entry: str) -> tuple[set[str], str]:
    """Extract (folded author keys, year) for APA, Harvard, and TÜBİTAK entries."""
    m = re.search(
        r"\(((?:1[89]|20)\d{2}[a-z]?|t\.y\.|n\.d\.)|"
        r"(?:^|[\s.])((?:1[89]|20)\d{2}[a-z]?|t\.y)\.(?:\s|$)",
        entry,
    )
    year = ""
    if m:
        raw_y = m.group(1) or m.group(2)
        year = "t.y." if raw_y in ("t.y", "t.y.") else raw_y[:4]
    head = _REF_NUMBER_PREFIX_RE.sub("", entry[: m.start()] if m else entry)
    first = re.split(r"[,.(]", head)[0].strip()
    folded_full = fold_tr(first, ascii_fold=True)
    tokens = folded_full.split()
    keys: set[str] = set()
    if folded_full:
        keys.add(folded_full)
    if tokens:
        keys.add(tokens[0])
    return keys, year


def _build_alias_expansion(
    institution_aliases: dict[str, list[str]] | None,
) -> dict[str, set[str]]:
    groups: dict[str, set[str]] = {}
    if not institution_aliases:
        return groups

    def _link(a: str, b: str) -> None:
        fa = fold_tr(a, ascii_fold=True).strip()
        fb = fold_tr(b, ascii_fold=True).strip()
        if not fa or not fb:
            return
        tokens = {fa, fb}
        if fa.split():
            tokens.add(fa.split()[0])
        if fb.split():
            tokens.add(fb.split()[0])
        merged = set(tokens)
        for tok in list(tokens):
            merged |= groups.get(tok, set())
        for tok in merged:
            groups[tok] = merged

    for canonical, aliases in institution_aliases.items():
        for alias in aliases:
            _link(canonical, alias)
    return groups


def _catalog_record_keys(
    rec: SourceRecord,
    alias_groups: dict[str, set[str]],
) -> tuple[str, str, set[str], str, str]:
    rec_id = rec.citekey or rec.source_id
    raw_doi = rec.identifiers.doi or rec.csl.DOI or ""
    doi = normalize_doi(raw_doi) or ""
    title_norm = norm_words(rec.csl.title)
    year = ""
    if rec.csl.issued and rec.csl.issued.date_parts and rec.csl.issued.date_parts[0]:
        year = str(rec.csl.issued.date_parts[0][0])
    keys: set[str] = set()
    if rec.csl.author:
        first_a = rec.csl.author[0]
        for cand in (first_a.family, first_a.literal):
            if cand:
                f = fold_tr(cand, ascii_fold=True)
                keys.add(f)
                if f.split():
                    keys.add(f.split()[0])
    expanded = set(keys)
    for k in list(keys):
        if k in alias_groups:
            expanded |= alias_groups[k]
    return rec_id, doi, expanded, year, title_norm


def _check_dois_against_catalog(
    entries: list[str],
    catalog: SourceCatalog,
    alias_groups: dict[str, set[str]],
) -> list[str]:
    if not catalog.sources or not entries:
        return []
    parsed_entries = [(e, *_entry_author_year(e), norm_words(e)) for e in entries]
    extracted = [_catalog_record_keys(r, alias_groups) for r in catalog.sources]
    known_dois = {doi for _, doi, _, _, _ in extracted if doi}

    problems: list[str] = []
    for rec_id, doi, rec_keys, rec_year, title_core in extracted:
        if not doi:
            continue
        use_title = len(title_core) >= 12 or (
            len(title_core.split()) >= 2 and len(title_core) >= 8
        )
        matched = [
            e
            for e, e_keys, e_year, folded_e in parsed_entries
            if use_title
            and title_core in folded_e
            and (not e_year or e_year == rec_year or bool(rec_keys & e_keys))
        ]
        if not matched:
            ay_matches = [
                e
                for e, e_keys, e_year, _ in parsed_entries
                if rec_year and e_year == rec_year and bool(rec_keys & e_keys)
            ]
            other_dois = known_dois - {doi}
            matched = [e for e in ay_matches if not any(od in e.lower() for od in other_dois)]

        if matched and not any(doi in e.lower() for e in matched):
            problems.append(f"Reference entry for catalog source {rec_id!r} is missing DOI ({doi})")
    return problems


def _expand_numeric_list(expr: str) -> set[int]:
    out: set[int] = set()
    for part in expr.split(","):
        p = part.strip()
        if not p:
            continue
        rng = re.split(r"\s*[-–—]\s*", p)
        if len(rng) == 2 and rng[0].isdigit() and rng[1].isdigit():
            lo, hi = int(rng[0]), int(rng[1])
            if 1 <= lo <= hi <= 999 and (hi - lo) <= 50:
                out.update(range(lo, hi + 1))
        elif p.isdigit():
            val = int(p)
            if 1 <= val <= 999:
                out.add(val)
    return out


def _extract_vancouver_paren_citations(body_text: str) -> set[int]:
    """Extract parenthetical Vancouver citations while ignoring age/group/list false positives."""
    cited: set[int] = set()
    for m in _PAREN_NUMERIC_CITE_RE.finditer(body_text):
        before = body_text[max(0, m.start() - 48) : m.start()]
        after = body_text[m.end() : min(len(body_text), m.end() + 16)]
        folded_before = fold_tr(before, ascii_fold=True)

        # Skip demographic, statistical, group-label, or unit-preceded parentheticals
        # (e.g., `ages (18-25)`, `Group A (12)`, `accuracy (95)`, `50 mg (12)`).
        if _VANCOUVER_NON_CITE_PREFIX_RE.search(folded_before):
            continue

        # Skip inline numbered list markers like `(1) first, (2) second` or `steps: (1) plan`.
        after_stripped = after.lstrip()
        has_punct_after = bool(after) and after[0] in ".,;:?!\n"
        if _VANCOUVER_LIST_PREFIX_RE.search(before) and not has_punct_after and after_stripped:
            continue

        # Require a preceding word character (>= 2 chars) so bare standalone `(95)` is skipped.
        if not re.search(r"[A-Za-zÇĞİÖŞÜçğıöşü]{2,}\s*$", before):
            continue

        cited.update(_expand_numeric_list(m.group(1)))
    return cited


def _check_citations_and_references(
    secs: dict[str, str],
    rules: dict[str, Any],
    ws: Workspace,
    *,
    citation_mode: str = "author-year",
    errors: list[str],
    warnings: list[str],
) -> dict[str, Any]:
    """Validate citation-reference correspondence, style consistency, and catalog DOIs."""
    ref_aliases = ("references", "bibliography", "kaynakca", "kaynaklar")
    ref_sec = _find_section(secs, ref_aliases)
    if ref_sec is None:
        return {"references_found": False, "citation_mode": citation_mode}

    ref_heading, ref_body = ref_sec
    entries = _extract_reference_entries(ref_body)
    body_text = "\n".join(
        _INLINE_CODE_RE.sub("", _strip_fences(_strip_comments(body)))
        for heading, body in secs.items()
        if heading != ref_heading
    )

    aliases = (
        ws.load_config().institution_aliases if ws.config_path.is_file() else None
    )
    alias_groups = _build_alias_expansion(aliases)
    all_cited_required = bool(_get_nested(rules, "citations.all_cited", True))
    doi_required = bool(_get_nested(rules, "citations.doi_required", True))

    check_info: dict[str, Any] = {
        "references_found": True,
        "reference_count": len(entries),
        "citation_mode": citation_mode,
    }

    if citation_mode in {"numeric-bracket", "numeric"}:
        cited_nums: set[int] = set()
        for m in _IEEE_RANGE_CITE_RE.finditer(body_text):
            lo, hi = int(m.group(1)), int(m.group(2))
            if 1 <= lo <= hi <= 999 and (hi - lo) <= 50:
                cited_nums.update(range(lo, hi + 1))
        for m in _BRACKET_NUMERIC_CITE_RE.finditer(body_text):
            cited_nums.update(_expand_numeric_list(m.group(1)))
        if citation_mode == "numeric":
            cited_nums.update(_extract_vancouver_paren_citations(body_text))

        ref_nums: set[int] = set()
        for idx, entry in enumerate(entries, start=1):
            rm = _REF_NUMBER_PREFIX_RE.match(entry)
            if rm:
                ref_nums.add(int(rm.group(1) or rm.group(2)))
            else:
                ref_nums.add(idx)

        missing_refs = sorted(cited_nums - ref_nums)
        uncited_refs = sorted(ref_nums - cited_nums)
        for num in missing_refs:
            errors.append(f"Numeric citation [{num}] has no matching entry in References")
        for num in uncited_refs:
            msg = f"Reference entry [{num}] is not cited in the manuscript body"
            (errors if all_cited_required else warnings).append(msg)

        if citation_mode == "numeric-bracket" and _APA_PAREN_CITE_RE.search(body_text):
            warnings.append(
                "Author-year parenthetical citation detected under IEEE numeric-bracket style"
            )

        check_info["cited_numbers"] = sorted(cited_nums)
        check_info["reference_numbers"] = sorted(ref_nums)
    else:
        cited_raw = extract_citations(body_text, institution_aliases=aliases)
        cited_norm = {(fold_tr(author, ascii_fold=True), year) for author, year in cited_raw}
        ref_key_sets = [_entry_author_year(entry) for entry in entries]

        extra_ignored = {
            fold_tr(str(tok), ascii_fold=True)
            for tok in (_get_nested(rules, "citations.ignore_tokens", []) or [])
        }
        ignored_keys = _NON_AUTHOR_STANDARD_KEYS | extra_ignored

        matched_ref_indices: set[int] = set()
        for c_key, c_year in sorted(cited_norm):
            c_tokens = {c_key}
            if c_key.split():
                c_tokens.add(c_key.split()[0])
            for tok in list(c_tokens):
                if tok in alias_groups:
                    c_tokens |= alias_groups[tok]
            hit = False
            for idx, (e_keys, e_year) in enumerate(ref_key_sets):
                if e_year == c_year and bool(c_tokens & e_keys):
                    hit = True
                    matched_ref_indices.add(idx)
            if not hit and c_key not in ignored_keys:
                errors.append(f"In-text citation missing from References: {c_key} ({c_year})")

        for idx, (e_keys, e_year) in enumerate(ref_key_sets):
            if idx not in matched_ref_indices and e_keys and e_year:
                msg = f"Reference entry not cited in text: {sorted(e_keys)[0]} ({e_year})"
                (errors if all_cited_required else warnings).append(msg)

        if citation_mode == "apa7":
            stray_brackets = _BRACKET_NUMERIC_CITE_RE.findall(body_text)
            if stray_brackets:
                errors.append(
                    f"Numeric bracket citation(s) {stray_brackets[:3]} violate "
                    "APA 7 author-year style"
                )

        check_info["cited_pairs"] = len(cited_norm)

    if doi_required and ws.catalog_path.is_file():
        catalog = ws.load_catalog()
        if catalog.sources:
            errors.extend(_check_dois_against_catalog(entries, catalog, alias_groups))

    return check_info


def _aggregate_level2_bodies(md: str) -> dict[str, str]:
    """Aggregate level-2 (``##``) section bodies including descendant ``###``+ prose.

    Descendant headings themselves are omitted so empty subsection scaffolds never
    satisfy ``min_chars`` / ``min_words`` bounds without actual body text.
    """
    text = md.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    bodies: dict[str, str] = {}
    current_h2: str | None = None
    in_fence = False
    fence_char = ""
    fence_len = 0

    for line in text.splitlines():
        if not in_fence:
            fm = _FENCE_OPEN_RE.match(line)
            if fm is not None:
                marker, info = fm.group(1), fm.group(2)
                if not (marker[0] == "`" and "`" in info):
                    in_fence = True
                    fence_char, fence_len = marker[0], len(marker)
                    if current_h2 is not None:
                        bodies[current_h2] += line + "\n"
                    continue
        else:
            cm = _FENCE_CLOSE_RE.match(line)
            if cm is not None:
                marker = cm.group(1)
                if marker[0] == fence_char and len(marker) >= fence_len:
                    in_fence = False
                    fence_char = ""
                    fence_len = 0
            if current_h2 is not None:
                bodies[current_h2] += line + "\n"
            continue

        hm = _ATX_HEADING_RE.match(line)
        if hm:
            level = len(hm.group(1))
            title = hm.group(2).strip()
            if level == 1:
                current_h2 = None
            elif level == 2:
                current_h2 = title
                if current_h2 in bodies:
                    if bodies[current_h2].strip():
                        bodies[current_h2] = bodies[current_h2].rstrip("\n") + "\n\n"
                else:
                    bodies[current_h2] = ""
            continue

        if current_h2 is not None:
            bodies[current_h2] += line + "\n"

    return bodies


def _check_required_sections(
    secs: dict[str, str],
    section_specs: Sequence[dict[str, Any]],
    *,
    md_text: str | None = None,
    stage: str | None = None,
    errors: list[str],
    results: list[dict[str, Any]],
) -> dict[str, str]:
    """Validate declarative required section presence and character/word bounds."""
    h2_bodies = _aggregate_level2_bodies(md_text) if md_text is not None else {}
    matched_headings: dict[str, str] = {}
    for spec in section_specs:
        sec_id = str(spec["id"])
        req_stages = spec.get("stages")
        if stage is not None and isinstance(req_stages, list) and stage not in req_stages:
            continue
        aliases = list(spec.get("aliases") or [sec_id])
        found = _find_section(secs, aliases)
        if found is None:
            errors.append(f"Required section missing: {sec_id} (expected one of {aliases[:4]})")
            results.append({"section": sec_id, "ok": False, "reason": "missing"})
            continue

        heading, body = found
        effective_body = h2_bodies.get(heading, body)
        matched_headings[sec_id] = heading
        chars = _clean_char_count(effective_body)
        words = _clean_word_count(effective_body)

        sec_ok = True
        min_chars = spec.get("min_chars")
        if isinstance(min_chars, int) and chars < min_chars:
            errors.append(
                f"Section '{heading}' too short: {chars} chars (minimum {min_chars} required)"
            )
            sec_ok = False

        min_words = spec.get("min_words")
        max_words = spec.get("max_words")
        if isinstance(min_words, int) and words < min_words:
            errors.append(
                f"Section '{heading}' too short: {words} words (minimum {min_words} required)"
            )
            sec_ok = False
        if isinstance(max_words, int) and words > max_words:
            errors.append(
                f"Section '{heading}' exceeds word limit: {words} words (maximum {max_words})"
            )
            sec_ok = False

        results.append(
            {
                "section": sec_id,
                "heading": heading,
                "chars": chars,
                "words": words,
                "ok": sec_ok,
            }
        )
    return matched_headings


def _check_keywords_line(
    secs: dict[str, str],
    md_text: str,
    *,
    min_kw: int | None,
    max_kw: int | None,
    aliases: Sequence[str] = ("keywords", "anahtar kelimeler"),
    errors: list[str],
    warnings: list[str] | None = None,
    missing_severity: str = "ignore",
    label: str = "keywords",
    results: list[dict[str, Any]],
) -> bool:
    if min_kw is None or max_kw is None:
        return False
    kw_line: str | None = None
    kw_sec = _find_section(secs, aliases)
    if kw_sec is not None:
        kw_lines = strip_markdown(_strip_comments(kw_sec[1])).splitlines()
        kw_line = next((ln.strip() for ln in kw_lines if ln.strip()), None)
    else:
        folded_doc = fold_tr(_strip_comments(md_text), ascii_fold=True)
        for alias in aliases:
            pat = re.compile(
                rf"(?:^|\n)\s*(?:[-*•]\s*)?\**{re.escape(alias)}\**\s*[:\-]\**\s*(.+)",
                flags=re.IGNORECASE,
            )
            m = pat.search(folded_doc)
            if m:
                kw_line = m.group(1).strip()
                break
    if not kw_line:
        if missing_severity == "error":
            errors.append(
                f"Required {label} line missing (expected {min_kw}-{max_kw} keywords)"
            )
            results.append(
                {"rule": f"{label} {min_kw}-{max_kw}", "value": 0, "ok": False, "missing": True}
            )
        elif missing_severity == "warning" and warnings is not None:
            warnings.append(
                f"Recommended {label} line missing (expected {min_kw}-{max_kw} keywords)"
            )
            results.append(
                {"rule": f"{label} {min_kw}-{max_kw}", "value": 0, "ok": False, "missing": True}
            )
        return False
    sep = ";" if ";" in kw_line else ","
    items = [p.strip() for p in strip_markdown(kw_line).split(sep) if p.strip()]
    ok = min_kw <= len(items) <= max_kw
    results.append({"rule": f"{label} {min_kw}-{max_kw}", "value": len(items), "ok": ok})
    if not ok:
        errors.append(
            f"Keyword count ({len(items)}) outside allowed range [{min_kw}, {max_kw}] ({label})"
        )
    return True


def _finalize_result(
    errors: list[str],
    warnings: list[str],
    checks: dict[str, Any],
    *,
    strict: bool,
) -> dict[str, Any]:
    if strict and warnings:
        errors.extend(f"[strict] {w}" for w in warnings)
    return {
        "ok": len(errors) == 0,
        "errors": errors,
        "warnings": warnings,
        "checks": checks,
    }


# ---------------------------------------------------------------------------
# 1. Literature Review (PRISMA 2020) Validator
# ---------------------------------------------------------------------------

_PRISMA_LABEL_MAP: tuple[tuple[str, tuple[re.Pattern[str], ...]], ...] = tuple(
    (key, tuple(re.compile(pat) for pat in patterns))
    for key, patterns in (
        (
            "other_removed_before_screening",
            (
                r"other reason",
                r"diger neden",
                r"automation tools",
                r"otomasyon\w*.*(?:cikarilan|elenen|dislanan)",
            ),
        ),
        (
            "duplicates_removed",
            (r"duplicate", r"mukerrer", r"tekrar\w*", r"yinele\w*"),
        ),
        (
            "records_identified",
            (
                r"records identified",
                r"identified",
                r"tanimlanan kayit",
                r"belirlenen kayit",
                r"saptanan kayit",
            ),
        ),
        (
            "reports_excluded_fulltext",
            (
                r"reports excluded",
                r"full-text excluded",
                r"full text excluded",
                r"tam met(?:in|n)\w*.*(?:dislanan|cikarilan)",
            ),
        ),
        (
            "records_excluded_title_abstract",
            (
                r"records excluded",
                r"title/abstract excluded",
                r"title and abstract excluded",
                r"taramada dislanan",
                r"baslik\w*\s*(?:ve|/)\s*ozet\w*.*(?:dislanan|elenen)",
            ),
        ),
        ("records_screened", (r"records screened", r"screened", r"taranan kayit")),
        ("reports_not_retrieved", (r"not retrieved", r"erisilemeyen", r"ulasilamayan")),
        (
            "reports_sought",
            (
                r"reports sought",
                r"sought for retrieval",
                r"tam met(?:in|n)\w*.*(?:aranan|istenen)",
                r"erisim\w*.*aranan",
            ),
        ),
        (
            "reports_assessed",
            (
                r"reports assessed",
                r"assessed for eligibility",
                r"uygunlu\w*(?:\s+\w+)?\s+degerlendirilen",
                r"tam met(?:in|n)\w*.*degerlendirilen",
            ),
        ),
        (
            "studies_included",
            (r"studies included", r"included in review", r"dahil edilen calisma", r"dahil edilen"),
        ),
    )
)


def _extract_prisma_counts_from_md(
    md_text: str,
    *,
    locale: str | None = None,
) -> dict[str, int] | None:
    cleaned = _strip_comments(md_text)
    tables = parse_pipe_tables(cleaned)
    counts: dict[str, int] = {}
    label_re = re.compile(r"(?<!\w)(?:stages?|steps?|prisma|items?|asama\w*|adim\w*)(?!\w)")
    count_re = re.compile(r"(?<!\w)(?:counts?|n|records?|sayi\w*|adet\w*|adedi)(?!\w)")

    for rows in tables:
        if not rows:
            continue
        headers = list(rows[0].keys())
        label_col: str | None = None
        count_candidates: list[str] = []
        for h in headers:
            fh = fold_tr(h, ascii_fold=True)
            if label_col is None and label_re.search(fh):
                label_col = h
                continue
            if count_re.search(fh):
                count_candidates.append(h)

        if label_col is None or not count_candidates:
            continue

        # Prefer the candidate column whose cells actually parse as numbers (tie-break rightmost).
        count_col = max(
            count_candidates,
            key=lambda col: (
                sum(
                    1
                    for row in rows
                    if _parse_number(row.get(col, ""), locale=locale) is not None
                ),
                headers.index(col),
            ),
        )

        matched_in_table: dict[str, int] = {}
        for row in rows:
            lbl = fold_tr(row.get(label_col, ""), ascii_fold=True)
            num = _parse_number(row.get(count_col, ""), locale=locale)
            if num is None or not math.isfinite(num):
                continue
            for key, patterns in _PRISMA_LABEL_MAP:
                if any(pat.search(lbl) for pat in patterns):
                    matched_in_table[key] = int(round(num))
                    break
        if len(matched_in_table) >= 3:
            counts.update(matched_in_table)
            break
    return counts or None


def _flatten_dual_branch_prisma_counts(dual: dict[str, Any]) -> dict[str, int]:
    """Sum ``database_register`` and ``other_methods`` branches into comparable totals."""
    sum_keys = (
        "records_identified",
        "duplicates_removed",
        "other_removed_before_screening",
        "records_screened",
        "records_excluded_title_abstract",
        "reports_sought",
        "reports_not_retrieved",
        "reports_assessed",
        "reports_excluded_fulltext",
    )
    branches = [
        b
        for bname in ("database_register", "other_methods")
        if isinstance((b := dual.get(bname)), dict)
    ]
    if not branches:
        return {}

    totals: dict[str, int] = {}
    for key in sum_keys:
        vals: list[int] = []
        valid = True
        for b in branches:
            if key not in b or b[key] is None:
                continue
            raw_v = b[key]
            if (
                isinstance(raw_v, bool)
                or not isinstance(raw_v, (int, float))
                or not math.isfinite(raw_v)
                or int(raw_v) != raw_v
            ):
                valid = False
                break
            vals.append(int(raw_v))
        if valid and vals:
            totals[key] = sum(vals)

    raw_studies = dual.get("studies_included")
    if (
        raw_studies is not None
        and not isinstance(raw_studies, bool)
        and isinstance(raw_studies, (int, float))
        and math.isfinite(raw_studies)
        and int(raw_studies) == raw_studies
    ):
        totals["studies_included"] = int(raw_studies)
    else:
        inc_vals = [
            int(b["reports_included"])
            for b in branches
            if isinstance(b.get("reports_included"), int)
            and not isinstance(b.get("reports_included"), bool)
        ]
        if inc_vals:
            totals["studies_included"] = sum(inc_vals)
    return totals


def _validate_prisma_counts(
    counts: dict[str, Any],
    errors: list[str],
    *,
    source_label: str,
) -> dict[str, Any]:
    parsed: dict[str, int] = {}
    int_keys = (
        "records_identified",
        "duplicates_removed",
        "other_removed_before_screening",
        "records_screened",
        "records_excluded_title_abstract",
        "reports_sought",
        "reports_not_retrieved",
        "reports_assessed",
        "reports_excluded_fulltext",
        "studies_included",
    )
    for k in int_keys:
        if k in counts and counts[k] is not None:
            val = counts[k]
            if (
                isinstance(val, bool)
                or not isinstance(val, (int, float))
                or not math.isfinite(val)
                or int(val) != val
            ):
                errors.append(
                    f"PRISMA ({source_label}) field {k!r} must be an integer, got {val!r}"
                )
                continue
            ival = int(val)
            if ival < 0:
                errors.append(f"PRISMA ({source_label}) field {k!r} cannot be negative ({ival})")
            parsed[k] = ival

    # Equation 1: identified - duplicates - other == screened
    if "records_identified" in parsed and "records_screened" in parsed:
        dups = parsed.get("duplicates_removed", 0)
        other = parsed.get("other_removed_before_screening", 0)
        expected = parsed["records_identified"] - dups - other
        if expected != parsed["records_screened"]:
            errors.append(
                f"PRISMA ({source_label}) screening mismatch: "
                f"records_identified ({parsed['records_identified']}) - duplicates ({dups})"
                f"{f' - other ({other})' if other else ''} = {expected}, "
                f"but records_screened = {parsed['records_screened']}"
            )

    # Equation 2: screened - excluded_title_abstract == reports_sought (or assessed)
    if "records_screened" in parsed and "records_excluded_title_abstract" in parsed:
        excl_ta = parsed["records_excluded_title_abstract"]
        after_screen = parsed["records_screened"] - excl_ta
        if "reports_sought" in parsed:
            if after_screen != parsed["reports_sought"]:
                errors.append(
                    f"PRISMA ({source_label}) retrieval mismatch: "
                    f"records_screened ({parsed['records_screened']}) - "
                    f"records_excluded_title_abstract ({excl_ta}) "
                    f"= {after_screen}, but reports_sought = {parsed['reports_sought']}"
                )
        elif "reports_assessed" in parsed:
            not_ret = parsed.get("reports_not_retrieved", 0)
            if after_screen - not_ret != parsed["reports_assessed"]:
                errors.append(
                    f"PRISMA ({source_label}) full-text assessment mismatch: "
                    f"expected {after_screen - not_ret}, "
                    f"got reports_assessed = {parsed['reports_assessed']}"
                )

    # Equation 3: reports_sought - reports_not_retrieved == reports_assessed
    if "reports_sought" in parsed and "reports_assessed" in parsed:
        not_ret = parsed.get("reports_not_retrieved", 0)
        expected_assessed = parsed["reports_sought"] - not_ret
        if expected_assessed != parsed["reports_assessed"]:
            errors.append(
                f"PRISMA ({source_label}) assessment mismatch: "
                f"reports_sought ({parsed['reports_sought']}) - "
                f"reports_not_retrieved ({not_ret}) = {expected_assessed}, "
                f"but reports_assessed = {parsed['reports_assessed']}"
            )

    # Equation 4: reports_assessed - reports_excluded_fulltext == studies_included
    if (
        "reports_assessed" in parsed
        and "reports_excluded_fulltext" in parsed
        and "studies_included" in parsed
    ):
        expected_inc = parsed["reports_assessed"] - parsed["reports_excluded_fulltext"]
        if expected_inc != parsed["studies_included"]:
            errors.append(
                f"PRISMA ({source_label}) inclusion mismatch: "
                f"reports_assessed ({parsed['reports_assessed']}) - "
                f"reports_excluded_fulltext ({parsed['reports_excluded_fulltext']}) "
                f"= {expected_inc}, but studies_included = {parsed['studies_included']}"
            )

    # Sanity bound: studies_included <= records_identified
    if "studies_included" in parsed and "records_identified" in parsed:
        if parsed["studies_included"] > parsed["records_identified"]:
            errors.append(
                f"PRISMA ({source_label}) impossible count: "
                f"studies_included ({parsed['studies_included']}) > "
                f"records_identified ({parsed['records_identified']})"
            )

    # Optional exclusion_reasons sum check
    reasons = counts.get("exclusion_reasons")
    if isinstance(reasons, dict) and "reports_excluded_fulltext" in parsed:
        reason_sum = 0
        for rname, rcount in reasons.items():
            if (
                isinstance(rcount, bool)
                or not isinstance(rcount, (int, float))
                or not math.isfinite(rcount)
                or int(rcount) != rcount
                or rcount < 0
            ):
                errors.append(
                    f"PRISMA ({source_label}) invalid exclusion reason count "
                    f"for {rname!r}: {rcount!r}"
                )
            else:
                reason_sum += int(rcount)
        if reason_sum != parsed["reports_excluded_fulltext"]:
            errors.append(
                f"PRISMA ({source_label}) full-text exclusion reasons sum ({reason_sum}) "
                f"!= reports_excluded_fulltext ({parsed['reports_excluded_fulltext']})"
            )

    return parsed


def validate_prisma_review(
    ws: Workspace,
    *,
    stage: str | None = None,
    strict: bool = False,
    packs_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Declarative PRISMA 2020 systematic literature review validator."""
    rules = _load_pack_rules_safe(ws, "literature-review", packs_dir=packs_dir)
    cfg = ws.load_config()
    norm_stage = (stage or "").strip().lower().replace("_", "-") or None

    errors: list[str] = []
    warnings: list[str] = []
    results: list[dict[str, Any]] = []
    checks: dict[str, Any] = {"stage": norm_stage}

    # 1. Always validate structured pack_config["prisma"] if present
    prisma_cfg = cfg.pack_config.get("prisma")
    cfg_counts: dict[str, int] | None = None
    dual_cfg_totals: dict[str, int] | None = None
    dual_cfg_ok = False
    if isinstance(prisma_cfg, dict):
        if "database_register" in prisma_cfg or "other_methods" in prisma_cfg:
            from research_intel.export.prisma_flow import validate_prisma_flow_counts

            db_errs, db_warns = validate_prisma_flow_counts(prisma_cfg, strict=False)
            errors.extend(db_errs)
            warnings.extend(db_warns)
            checks["prisma_dual_branch_config"] = prisma_cfg
            dual_cfg_totals = _flatten_dual_branch_prisma_counts(prisma_cfg)
            dual_cfg_ok = len(db_errs) == 0 and bool(dual_cfg_totals)
        else:
            cfg_counts = _validate_prisma_counts(prisma_cfg, errors, source_label="pack_config")
            checks["prisma_config"] = cfg_counts

    # 1b. Dual-screener ledger (sources/screening.jsonl): CG5 fail-closed on unresolved FT conflicts
    screening_path = ws.sources_dir / "screening.jsonl"
    ledger_totals: dict[str, int] | None = None
    ledger_has_counts = False
    ledger_ok = False
    if screening_path.is_file():
        from research_intel.audit.screening import summarize_screening
        from research_intel.export.prisma_flow import (
            compute_prisma_counts,
            validate_prisma_flow_counts,
        )

        scr_summary = summarize_screening(ws)
        checks["screening_ledger"] = scr_summary
        ft_info = scr_summary["stages"]["full_text"]
        if ft_info["conflicts_pending"] > 0:
            errors.append(
                f"PRISMA CG5 blocked: {ft_info['conflicts_pending']} unresolved full-text "
                f"screening conflict(s) ({ft_info['conflicts_pending_ids']}); resolve via "
                "'ri screen resolve'."
            )
        ta_info = scr_summary["stages"]["title_abstract"]
        if ta_info["conflicts_pending"] > 0 and not scr_summary["auto_advance_uncertain"]:
            warnings.append(
                f"PRISMA screening: {ta_info['conflicts_pending']} unresolved title/abstract "
                f"conflict(s) ({ta_info['conflicts_pending_ids']})."
            )
        ledger_counts = compute_prisma_counts(ws)
        l_errs, l_warns = validate_prisma_flow_counts(ledger_counts, strict=False)
        for le in l_errs:
            if le not in errors:
                errors.append(le)
        for lw in l_warns:
            if lw not in warnings:
                warnings.append(lw)
        checks["prisma_dual_branch"] = ledger_counts
        ledger_totals = _flatten_dual_branch_prisma_counts(ledger_counts)
        has_nonempty_ledger = screening_path.stat().st_size > 0
        ledger_has_counts = has_nonempty_ledger and (
            ledger_totals.get("records_identified", 0) > 0
            or ledger_totals.get("records_screened", 0) > 0
        )
        ledger_ok = len(l_errs) == 0 and ledger_has_counts

    has_structured_counts = bool(cfg_counts) or bool(dual_cfg_totals) or ledger_has_counts

    # 2. Locate protocol or systematic review deliverable
    is_protocol = norm_stage == "protocol"
    protocol_cands = tuple(
        _get_nested(rules, "document_candidates.protocol", [])
        or ("outputs/drafts/review-protocol.md", "outputs/review-protocol.md")
    )
    review_cands = tuple(
        _get_nested(rules, "document_candidates.review", [])
        or (
            "outputs/drafts/systematic-review.md",
            "outputs/systematic-review.md",
            "outputs/drafts/review.md",
        )
    )

    if is_protocol:
        doc_path = _locate_document(ws, ("review_protocol", "protocol"), protocol_cands)
    else:
        doc_path = _locate_document(ws, ("systematic_review", "review"), review_cands)
        if doc_path is None and norm_stage is None:
            doc_path = _locate_document(ws, ("review_protocol", "protocol"), protocol_cands)
            if doc_path is not None:
                is_protocol = True

    if doc_path is None:
        msg = (
            "PRISMA review protocol (outputs/drafts/review-protocol.md) not found"
            if is_protocol
            else "Systematic review manuscript (outputs/drafts/systematic-review.md) not found"
        )
        if norm_stage in {"protocol", "screen", "extract", "synthesize", "audit"} or strict:
            errors.append(msg)
        else:
            warnings.append(msg)
        checks["document_found"] = False
        return _finalize_result(errors, warnings, checks, strict=strict)

    md_text = read_text_utf8(doc_path)
    secs = parse_markdown_sections(md_text, max_level=3)
    checks["document_found"] = True
    checks["file"] = str(doc_path)
    checks["document_kind"] = "protocol" if is_protocol else "systematic_review"

    # 3. Required sections
    sec_specs = (
        rules.get("protocol_required_sections", [])
        if is_protocol
        else rules.get("review_required_sections", [])
    )
    _check_required_sections(
        secs, sec_specs, md_text=md_text, stage=norm_stage, errors=errors, results=results
    )

    # 4. Inclusion/exclusion criteria, search databases & risk-of-bias elements
    folded_body = fold_tr(_strip_comments(md_text), ascii_fold=True)
    for elem in rules.get("methods_required_elements", []):
        elem_id = str(elem["id"])
        req_in_protocol = bool(elem.get("required_in_protocol", True))
        if is_protocol and not req_in_protocol:
            continue
        keywords = [fold_tr(str(k), ascii_fold=True) for k in elem.get("keywords", [])]
        if keywords and not any(k in folded_body for k in keywords):
            errors.append(
                f"PRISMA 2020 required methodological element missing: {elem_id} "
                f"(expected keywords such as {elem.get('keywords', [])[:4]})"
            )

    # 5. PRISMA flow counts in Markdown + cross-check with pack_config / dual-branch / ledger
    md_counts = _extract_prisma_counts_from_md(md_text, locale=cfg.locale)
    if md_counts is not None:
        parsed_md = _validate_prisma_counts(md_counts, errors, source_label="markdown_table")
        checks["prisma_table"] = parsed_md
        if cfg_counts is not None:
            for k in sorted(set(cfg_counts) & set(parsed_md)):
                if cfg_counts[k] != parsed_md[k]:
                    errors.append(
                        f"PRISMA count mismatch between pack_config and Markdown table for {k!r}: "
                        f"config={cfg_counts[k]} vs markdown={parsed_md[k]}"
                    )
        elif dual_cfg_ok and dual_cfg_totals:
            for k in sorted(set(dual_cfg_totals) & set(parsed_md)):
                if dual_cfg_totals[k] != parsed_md[k]:
                    errors.append(
                        f"PRISMA count mismatch between dual-branch pack_config and Markdown "
                        f"table for {k!r}: config={dual_cfg_totals[k]} vs markdown={parsed_md[k]}"
                    )
        elif ledger_ok and ledger_totals:
            for k in sorted(set(ledger_totals) & set(parsed_md)):
                if ledger_totals[k] != parsed_md[k]:
                    errors.append(
                        f"PRISMA count mismatch between screening.jsonl and Markdown table for "
                        f"{k!r}: ledger={ledger_totals[k]} vs markdown={parsed_md[k]}"
                    )
    elif not is_protocol and not has_structured_counts:
        errors.append(
            "PRISMA 2020 flow counts missing: provide a PRISMA flow summary table in the review, "
            "pack_config['prisma'] counts, or a populated sources/screening.jsonl ledger"
        )

    # 6. Placeholders, relative links, citations & catalog DOIs
    checks["placeholders"] = _check_placeholders(md_text, rules, errors)
    checks["relative_links"] = _check_relative_links(md_text, errors)
    if not is_protocol:
        checks["citations"] = _check_citations_and_references(
            secs, rules, ws, citation_mode="author-year", errors=errors, warnings=warnings
        )
    checks["sections"] = results
    return _finalize_result(errors, warnings, checks, strict=strict)


# ---------------------------------------------------------------------------
# 2. Journal Article (IMRaD + APA7 / IEEE / Vancouver) Validator
# ---------------------------------------------------------------------------


def _has_disclosure_statement(
    secs: dict[str, str],
    md_text: str,
    aliases: Sequence[str],
) -> bool:
    if _find_section(secs, aliases) is not None:
        return True
    cleaned = fold_tr(_strip_comments(md_text), ascii_fold=True)
    for alias in aliases:
        fa = fold_tr(alias, ascii_fold=True).strip()
        if not fa:
            continue
        if re.search(rf"(?:^|\n)\s*(?:[-*•]\s*)?\**{re.escape(fa)}\**\s*[:\-]\s*\S+", cleaned):
            return True
    return False


def validate_imrad_article(
    ws: Workspace,
    *,
    stage: str | None = None,
    strict: bool = False,
    packs_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Declarative IMRaD journal article validator supporting apa7, ieee, and vancouver."""
    rules = _load_pack_rules_safe(ws, "journal-article", packs_dir=packs_dir)
    cfg = ws.load_config()
    norm_stage = (stage or "").strip().lower().replace("_", "-") or None

    errors: list[str] = []
    warnings: list[str] = []
    results: list[dict[str, Any]] = []
    checks: dict[str, Any] = {"stage": norm_stage}

    # 1. Style profile validation (apa7 | ieee | vancouver)
    allowed_profiles = list(rules.get("allowed_style_profiles") or ["apa7", "ieee", "vancouver"])
    default_profile = str(rules.get("default_style_profile") or "ieee")
    raw_profile = (
        cfg.pack_config.get("style_profile")
        or cfg.pack_config.get("citation_style")
        or default_profile
    )
    style_profile = str(raw_profile).strip().lower()
    checks["style_profile"] = style_profile
    if style_profile not in allowed_profiles:
        errors.append(
            f"Unsupported journal style_profile {style_profile!r}; "
            f"must be one of {allowed_profiles}"
        )
        profile_cfg: dict[str, Any] = (
            rules.get("style_profiles", {}).get(default_profile, {})
        )
    else:
        profile_cfg = rules.get("style_profiles", {}).get(style_profile, {})

    # 2. Optional revise-and-resubmit response letter check
    if norm_stage == "revise-and-resubmit":
        resp_cands = tuple(
            _get_nested(rules, "document_candidates.response_to_reviewers", [])
            or (
                "outputs/drafts/response-to-reviewers.md",
                "outputs/response-to-reviewers.md",
            )
        )
        resp_path = _locate_document(ws, ("response_to_reviewers", "response"), resp_cands)
        if resp_path is None:
            errors.append(
                "Response-to-reviewers document (outputs/drafts/response-to-reviewers.md) missing "
                "for revise-and-resubmit stage"
            )
            checks["response_to_reviewers"] = {"found": False}
        else:
            resp_text = read_text_utf8(resp_path)
            resp_placeholders = _check_placeholders(resp_text, rules, errors)
            checks["response_to_reviewers"] = {
                "found": True,
                "file": str(resp_path),
                "placeholders": resp_placeholders,
            }

    # 3. Locate IMRaD manuscript
    ms_cands = tuple(
        _get_nested(rules, "document_candidates.manuscript", [])
        or (
            "outputs/drafts/imrad-manuscript.md",
            "outputs/drafts/manuscript.md",
            "outputs/manuscript.md",
        )
    )
    doc_path = _locate_document(ws, ("manuscript", "imrad_manuscript", "article"), ms_cands)
    if doc_path is None:
        msg = "IMRaD manuscript (outputs/drafts/imrad-manuscript.md) not found"
        if norm_stage in {"draft", "audit", "submit", "revise-and-resubmit"} or strict:
            errors.append(msg)
        else:
            warnings.append(msg)
        checks["document_found"] = False
        return _finalize_result(errors, warnings, checks, strict=strict)

    md_text = read_text_utf8(doc_path)
    secs = parse_markdown_sections(md_text, max_level=3)
    checks["document_found"] = True
    checks["file"] = str(doc_path)

    # 4. Required IMRaD sections + style-profile abstract word bounds
    sec_specs: list[dict[str, Any]] = []
    for raw_spec in rules.get("required_sections", []):
        spec = dict(raw_spec)
        if spec.get("id") == "abstract":
            if "abstract_min_words" in profile_cfg:
                spec["min_words"] = int(profile_cfg["abstract_min_words"])
            if "abstract_max_words" in profile_cfg:
                spec["max_words"] = int(profile_cfg["abstract_max_words"])
        sec_specs.append(spec)
    _check_required_sections(
        secs, sec_specs, md_text=md_text, stage=norm_stage, errors=errors, results=results
    )

    # 5. Keywords check (warn when omitted; error when out of range)
    _check_keywords_line(
        secs,
        md_text,
        min_kw=profile_cfg.get("keywords_min"),
        max_kw=profile_cfg.get("keywords_max"),
        errors=errors,
        warnings=warnings,
        missing_severity="warning",
        label="journal keywords",
        results=results,
    )

    # 6. Mandatory ethics & data-availability disclosures (optional AI warning)
    disclosure_status: dict[str, bool] = {}
    for disc in rules.get("required_disclosures", []):
        did = str(disc["id"])
        aliases = list(disc.get("aliases") or [did])
        present = _has_disclosure_statement(secs, md_text, aliases)
        disclosure_status[did] = present
        if not present:
            if disc.get("severity", "error") == "warning":
                warnings.append(f"Recommended journal disclosure missing: {did}")
            else:
                errors.append(
                    f"Required journal disclosure missing: {did} "
                    f"(include a heading or labeled statement such as {aliases[:3]})"
                )
    checks["disclosures"] = disclosure_status

    # 7. Citations matching active style profile, placeholders, relative links
    citation_mode = str(profile_cfg.get("citation_style") or "numeric-bracket")
    if style_profile == "apa7":
        citation_mode = "apa7"
    checks["citations"] = _check_citations_and_references(
        secs, rules, ws, citation_mode=citation_mode, errors=errors, warnings=warnings
    )
    checks["placeholders"] = _check_placeholders(md_text, rules, errors)
    checks["relative_links"] = _check_relative_links(md_text, errors)
    checks["sections"] = results
    return _finalize_result(errors, warnings, checks, strict=strict)


# ---------------------------------------------------------------------------
# 3. Thesis / Dissertation (Bilingual TR+EN Abstract + Chapters) Validator
# ---------------------------------------------------------------------------


def validate_thesis_workspace(
    ws: Workspace,
    *,
    stage: str | None = None,
    strict: bool = False,
    packs_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Declarative graduate thesis validator (chapter structure + bilingual TR/EN abstracts)."""
    rules = _load_pack_rules_safe(ws, "thesis", packs_dir=packs_dir)
    cfg = ws.load_config()
    norm_stage = (stage or "").strip().lower().replace("_", "-") or None

    errors: list[str] = []
    warnings: list[str] = []
    results: list[dict[str, Any]] = []
    checks: dict[str, Any] = {"stage": norm_stage}

    cands = tuple(
        _get_nested(rules, "document_candidates", [])
        or (
            "outputs/drafts/thesis.md",
            "outputs/drafts/dissertation.md",
            "outputs/drafts/thesis-outline.md",
            "outputs/thesis.md",
        )
    )
    doc_path = _locate_document(ws, ("thesis", "dissertation", "outline"), cands)
    if doc_path is None:
        msg = "Thesis manuscript/outline (outputs/drafts/thesis.md) not found"
        if (
            norm_stage
            in {"proposal", "literature", "methodology", "findings", "writing", "defense-ready"}
            or strict
        ):
            errors.append(msg)
        else:
            warnings.append(msg)
        checks["document_found"] = False
        return _finalize_result(errors, warnings, checks, strict=strict)

    md_text = read_text_utf8(doc_path)
    secs = parse_markdown_sections(md_text, max_level=3)
    checks["document_found"] = True
    checks["file"] = str(doc_path)

    # 1. Bilingual Turkish (Özet) + English (Abstract) verification
    bi_cfg = rules.get("bilingual_abstract") or {}
    require_bilingual = cfg.pack_config.get(
        "require_bilingual_abstract", bool(bi_cfg.get("required", True))
    )
    tr_aliases = list(bi_cfg.get("tr_aliases") or ["ozet", "turkce ozet"])
    en_aliases = list(bi_cfg.get("en_aliases") or ["abstract", "english abstract"])
    abs_min = int(bi_cfg.get("min_words", 50))
    abs_max = int(bi_cfg.get("max_words", 350))

    tr_sec = _find_section(secs, tr_aliases)
    en_sec = _find_section(secs, en_aliases, exclude_headings={tr_sec[0]} if tr_sec else None)

    bilingual_check: dict[str, Any] = {
        "required": bool(require_bilingual),
        "tr_found": tr_sec is not None,
        "en_found": en_sec is not None,
    }

    if require_bilingual:
        if tr_sec is None:
            errors.append("Bilingual thesis requirement failed: Turkish 'Özet' section is missing")
        if en_sec is None:
            errors.append(
                "Bilingual thesis requirement failed: English 'Abstract' section is missing"
            )
    else:
        if tr_sec is None and en_sec is None:
            errors.append("Thesis must include an Abstract ('Özet' or 'Abstract') section")

    for label, sec in (("Özet (TR)", tr_sec), ("Abstract (EN)", en_sec)):
        if sec is None:
            continue
        words = _clean_word_count(sec[1])
        bilingual_check[f"{label}_words"] = words
        if words < abs_min:
            errors.append(f"Thesis {label} too short: {words} words (minimum {abs_min})")
        elif words > abs_max:
            errors.append(f"Thesis {label} exceeds word limit: {words} words (maximum {abs_max})")

    if tr_sec is not None and en_sec is not None:
        kw_line_re = re.compile(
            r"(?:^|\n)\s*(?:[-*•]\s*)?\**(?:anahtar\s+kelimeler|anahtar\s+s[oö]zc[uü]kler|"
            r"keywords?|key\s+words?)\**\s*[:\-]\**[^\n]*",
            flags=re.IGNORECASE,
        )
        tr_clean = kw_line_re.sub("", _strip_comments(tr_sec[1]))
        en_clean = kw_line_re.sub("", _strip_comments(en_sec[1]))
        tr_norm = norm_words(strip_markdown(tr_clean))
        en_norm = norm_words(strip_markdown(en_clean))
        if tr_norm and tr_norm == en_norm:
            errors.append(
                "Bilingual thesis 'Özet' and 'Abstract' contain identical text; "
                "provide distinct Turkish and English abstracts"
            )
    checks["bilingual_abstract"] = bilingual_check

    # 1b. Enforce thesis bilingual_abstract keywords_min / keywords_max bounds
    kw_min = bi_cfg.get("keywords_min")
    kw_max = bi_cfg.get("keywords_max")
    if kw_min is not None and kw_max is not None:
        tr_kw_found = _check_keywords_line(
            secs,
            md_text,
            min_kw=int(kw_min),
            max_kw=int(kw_max),
            aliases=("anahtar kelimeler", "anahtar sozcukler"),
            errors=errors,
            warnings=warnings,
            missing_severity="ignore",
            label="thesis TR keywords",
            results=results,
        )
        en_kw_found = _check_keywords_line(
            secs,
            md_text,
            min_kw=int(kw_min),
            max_kw=int(kw_max),
            aliases=("keywords", "key words"),
            errors=errors,
            warnings=warnings,
            missing_severity="ignore",
            label="thesis EN keywords",
            results=results,
        )
        bilingual_check["tr_keywords_found"] = tr_kw_found
        bilingual_check["en_keywords_found"] = en_kw_found
        if not tr_kw_found and not en_kw_found:
            warnings.append(
                f"Recommended thesis keywords line missing (expected {kw_min}-{kw_max} keywords)"
            )

    # 2. Required chapters (stage-aware)
    _check_required_sections(
        secs,
        rules.get("required_chapters", []),
        md_text=md_text,
        stage=norm_stage,
        errors=errors,
        results=results,
    )

    # 3. Ethics / Originality declaration
    ethics_cfg = rules.get("ethics_declaration") or {}
    ethics_stages = set(ethics_cfg.get("stages") or ["writing", "defense-ready"])
    need_ethics = (
        norm_stage is None
        or norm_stage in ethics_stages
        or cfg.privacy_policy.ethics_approval_required
    )
    if need_ethics:
        eth_aliases = list(
            ethics_cfg.get("aliases")
            or [
                "ethics",
                "ethical approval",
                "declaration of originality",
                "etik",
                "etik kurul",
                "ozgunluk beyani",
            ]
        )
        has_ethics = _has_disclosure_statement(secs, md_text, eth_aliases)
        checks["ethics_declaration"] = has_ethics
        if not has_ethics:
            errors.append(
                "Thesis ethics/originality declaration missing (add an Ethics/Originality "
                "section or labeled statement)"
            )

    # 4. Citations, placeholders, relative links
    checks["citations"] = _check_citations_and_references(
        secs, rules, ws, citation_mode="author-year", errors=errors, warnings=warnings
    )
    checks["placeholders"] = _check_placeholders(md_text, rules, errors)
    checks["relative_links"] = _check_relative_links(md_text, errors)
    checks["sections"] = results
    return _finalize_result(errors, warnings, checks, strict=strict)


# ---------------------------------------------------------------------------
# 4. Generic Grant Proposal (Work Packages + Budget Sum + Risks) Validator
# ---------------------------------------------------------------------------


def _check_grant_work_plan(
    secs: dict[str, str],
    rules: dict[str, Any],
    pack_config: dict[str, Any],
    errors: list[str],
    warnings: list[str],
    *,
    locale: str | None = None,
) -> dict[str, Any]:
    wp_rules = rules.get("work_plan") or {}
    aliases = list(
        wp_rules.get("section_aliases")
        or ["work plan", "work packages", "timeline", "calisma takvimi", "is paketleri"]
    )
    wp_sec = _find_section(secs, aliases)
    if wp_sec is None:
        return {"found": False}

    tables = parse_pipe_tables(_strip_comments(wp_sec[1]))
    if not tables or not tables[0]:
        errors.append("Grant Work Plan section must contain a non-empty work-package table")
        return {"found": True, "table_found": False}

    rows = tables[0]
    headers = list(rows[0].keys())

    def _pick_col_re(*patterns: str, exclude: set[str] | None = None) -> str | None:
        skip = exclude or set()
        for h in headers:
            if h in skip:
                continue
            fh = fold_tr(h, ascii_fold=True)
            if any(re.search(pat, fh) for pat in patterns):
                return h
        return None

    col_wp = _pick_col_re(
        r"(?<!\w)(?:wp|work\s+package\w*|package\w*|tasks?|is\s+paket\w*|faaliyet\w*)(?!\w)"
    )
    used_cols: set[str] = {col_wp} if col_wp else set()
    col_month = _pick_col_re(
        r"(?<!\w)(?:months?|duration\w*|timeline\w*|ay|aylar\w*|sure\w*)(?!\w)",
        exclude=used_cols,
    )
    if col_month:
        used_cols.add(col_month)
    col_pct = _pick_col_re(
        r"(?<!\w)(?:weights?|contributions?|shares?|katki\w*)(?!\w)",
        r"%",
        exclude=used_cols,
    )

    max_months = int(
        pack_config.get("max_months")
        or pack_config.get("duration_months")
        or wp_rules.get("default_max_months", 36)
    )
    min_wps = int(wp_rules.get("min_work_packages", 2))
    target_pct = int(wp_rules.get("contribution_total", 100))

    wp_count = 0
    total_pct = 0.0
    has_pct_values = False
    observed_max_month = 0
    iso_ym_points: list[tuple[int, int]] = []

    for row in rows:
        first_cell = fold_tr(next(iter(row.values()), ""), ascii_fold=True).strip()
        wp_cell = fold_tr(row.get(col_wp, ""), ascii_fold=True).strip() if col_wp else first_cell
        if first_cell in _SUMMARY_ROW_TOKENS or wp_cell in _SUMMARY_ROW_TOKENS:
            continue

        wp_count += 1
        if col_pct is not None:
            cell = row.get(col_pct, "")
            pct_matches = re.findall(r"%\s*(\d+(?:[.,]\d+)?)|(\d+(?:[.,]\d+)?)\s*%", cell)
            if pct_matches:
                has_pct_values = True
                raw_val = pct_matches[-1][0] or pct_matches[-1][1]
                parsed = _parse_number(raw_val, locale=locale)
                if parsed is not None:
                    total_pct += parsed
            else:
                parsed = _parse_number(cell, locale=locale)
                if parsed is not None:
                    has_pct_values = True
                    total_pct += parsed

        if col_month is not None:
            month_cell = row.get(col_month, "")
            ym_hits = _ISO_YM_RE.findall(month_cell)
            if ym_hits:
                for y_str, m_str in ym_hits:
                    iso_ym_points.append((int(y_str), int(m_str)))
            else:
                cleaned_m = _YEAR_4DIGIT_RE.sub(" ", month_cell)
                months = [int(x) for x in re.findall(r"\d+", cleaned_m)]
                if months:
                    observed_max_month = max(observed_max_month, max(months))

    if iso_ym_points:
        min_y, min_m = min(iso_ym_points)
        max_y, max_m = max(iso_ym_points)
        span_months = (max_y - min_y) * 12 + (max_m - min_m) + 1
        observed_max_month = max(observed_max_month, span_months)

    if wp_count < min_wps:
        errors.append(
            f"Grant work plan must include at least {min_wps} work packages (found {wp_count})"
        )

    if col_pct is not None and has_pct_values:
        if not math.isclose(total_pct, float(target_pct), abs_tol=0.01):
            errors.append(
                f"Work-package contribution weights must sum to {target_pct}% "
                f"(got {total_pct:g}%)"
            )
    elif col_pct is None:
        warnings.append("Work-package table has no contribution/weight (%) column")

    if col_month is not None:
        if observed_max_month <= 0:
            errors.append("Work-package timeline contains no valid month numbers")
        elif observed_max_month > max_months:
            errors.append(
                f"Work-package duration ({observed_max_month} months) "
                f"exceeds limit ({max_months} months)"
            )

    return {
        "found": True,
        "table_found": True,
        "work_package_count": wp_count,
        "contribution_sum": total_pct if has_pct_values else None,
        "max_month": observed_max_month,
        "max_months_limit": max_months,
    }


def _check_grant_budget(
    secs: dict[str, str] | None,
    rules: dict[str, Any],
    pack_config: dict[str, Any],
    errors: list[str],
    *,
    locale: str | None = None,
) -> dict[str, Any]:
    budget_rules = rules.get("budget") or {}
    cfg_budget = pack_config.get("budget")
    max_amount: float | None = None
    if isinstance(cfg_budget, dict) and isinstance(cfg_budget.get("max_amount"), (int, float)):
        max_amount = float(cfg_budget["max_amount"])
    elif isinstance(budget_rules.get("default_max_budget"), (int, float)):
        max_amount = float(budget_rules["default_max_budget"])

    excluded_raw = list(budget_rules.get("excluded_items") or [])
    if isinstance(cfg_budget, dict) and isinstance(cfg_budget.get("excluded_items"), list):
        excluded_raw.extend(cfg_budget["excluded_items"])
    excluded_norm = [fold_tr(str(x), ascii_fold=True).split("(")[0].strip() for x in excluded_raw]

    info: dict[str, Any] = {"max_amount": max_amount}
    cfg_total: float | None = None

    # 1. Validate pack_config["budget"] if present
    if isinstance(cfg_budget, dict):
        items = cfg_budget.get("items")
        declared = cfg_budget.get("total")
        if isinstance(items, dict):
            item_sum = 0.0
            for cat, amt in items.items():
                if isinstance(amt, bool) or not isinstance(amt, (int, float)):
                    errors.append(f"Budget config item {cat!r} has non-numeric amount: {amt!r}")
                    continue
                if amt < 0:
                    errors.append(f"Budget config item {cat!r} cannot be negative ({amt})")
                item_sum += float(amt)
                fcat = fold_tr(str(cat), ascii_fold=True)
                for ex in excluded_norm:
                    if ex and ex in fcat and amt > 0:
                        errors.append(
                            f"Excluded budget category used in pack_config: {cat} ({amt})"
                        )
            info["config_items_sum"] = round(item_sum, 2)
            if isinstance(declared, (int, float)):
                cfg_total = float(declared)
                if not math.isclose(item_sum, cfg_total, abs_tol=0.01):
                    errors.append(
                        f"Budget config items sum ({item_sum:g}) does not match declared total "
                        f"({cfg_total:g})"
                    )
            else:
                cfg_total = item_sum
        elif isinstance(declared, (int, float)):
            cfg_total = float(declared)

        if cfg_total is not None:
            info["config_total"] = round(cfg_total, 2)
            if cfg_total < 0:
                errors.append(f"Budget total cannot be negative ({cfg_total:g})")
            if max_amount is not None and cfg_total > max_amount:
                errors.append(
                    f"Budget total ({cfg_total:g}) exceeds maximum allowed cap ({max_amount:g})"
                )

    # 2. Validate Markdown Budget table if document sections are available
    if secs is not None:
        aliases = list(
            budget_rules.get("section_aliases")
            or ["budget", "budget justification", "butce", "butce gerekcesi"]
        )
        b_sec = _find_section(secs, aliases)
        if b_sec is not None:
            tables = parse_pipe_tables(_strip_comments(b_sec[1]))
            if not tables or not tables[0]:
                errors.append("Grant Budget section must contain a structured budget table")
                info["table_found"] = False
                return info

            rows = tables[0]
            headers = list(rows[0].keys())
            cat_re = re.compile(
                r"(?<!\w)(?:categor\w*|items?|lines?|kalem\w*|gider\w*|tur|turu|turler\w*)(?!\w)"
            )
            strong_amt_re = re.compile(
                r"(?<!\w)(?:amounts?|costs?|tutar\w*|maliyet\w*|total|toplam)(?!\w)"
            )
            weak_amt_re = re.compile(r"(?<!\w)(?:budget\w*|butce\w*)(?!\w)")

            # Pick category column first so "Budget Category" never collides with col_amount.
            col_cat: str | None = None
            for h in headers:
                if cat_re.search(fold_tr(h, ascii_fold=True)):
                    col_cat = h
                    break

            amt_candidates = [
                (2, h)
                for h in headers
                if h != col_cat and strong_amt_re.search(fold_tr(h, ascii_fold=True))
            ]
            amt_candidates.extend(
                (1, h)
                for h in headers
                if h != col_cat
                and not strong_amt_re.search(fold_tr(h, ascii_fold=True))
                and weak_amt_re.search(fold_tr(h, ascii_fold=True))
            )
            col_amount: str | None = None
            if amt_candidates:
                _, col_amount = max(
                    amt_candidates,
                    key=lambda item: (
                        sum(
                            1
                            for row in rows
                            if _parse_number(row.get(item[1], ""), locale=locale) is not None
                        ),
                        item[0],
                        headers.index(item[1]),
                    ),
                )

            if col_amount is None:
                errors.append("Grant Budget table is missing an Amount/Cost/Tutar column")
                info["table_found"] = True
                return info

            line_sum = 0.0
            declared_row_total: float | None = None
            line_count = 0
            for row in rows:
                first_cell = fold_tr(next(iter(row.values()), ""), ascii_fold=True).strip()
                cat_cell = (
                    fold_tr(row.get(col_cat, ""), ascii_fold=True).strip()
                    if col_cat
                    else first_cell
                )
                amt = _parse_number(row.get(col_amount, ""), locale=locale)
                is_total = (
                    first_cell in _SUMMARY_ROW_TOKENS
                    or cat_cell in _SUMMARY_ROW_TOKENS
                    or first_cell.startswith("total")
                    or first_cell.startswith("toplam")
                )
                if is_total:
                    if amt is not None:
                        declared_row_total = amt
                    continue
                if amt is None:
                    errors.append(
                        f"Budget table row has unparseable amount in column {col_amount!r}: "
                        f"{row.get(col_amount, '')!r}"
                    )
                    continue
                if amt < 0:
                    errors.append(f"Budget table row has negative amount: {amt:g}")
                line_sum += amt
                line_count += 1
                for ex in excluded_norm:
                    if ex and ex in cat_cell and amt > 0:
                        errors.append(f"Excluded budget category in table: {cat_cell} ({amt:g})")

            info["table_found"] = True
            info["table_line_count"] = line_count
            info["table_items_sum"] = round(line_sum, 2)
            info["table_declared_total"] = (
                round(declared_row_total, 2) if declared_row_total is not None else None
            )

            if line_count == 0:
                errors.append("Grant Budget table must contain at least one budget line item")
            if declared_row_total is not None and not math.isclose(
                line_sum, declared_row_total, abs_tol=0.01
            ):
                errors.append(
                    f"Grant Budget table items sum ({line_sum:g}) does not match Total row "
                    f"({declared_row_total:g})"
                )
            effective_table_total = (
                declared_row_total if declared_row_total is not None else line_sum
            )
            if max_amount is not None and effective_table_total > max_amount:
                errors.append(
                    f"Grant Budget table total ({effective_table_total:g}) exceeds maximum cap "
                    f"({max_amount:g})"
                )
            if cfg_total is not None and not math.isclose(
                effective_table_total, cfg_total, abs_tol=0.01
            ):
                errors.append(
                    f"Budget mismatch between pack_config ({cfg_total:g}) and Markdown table "
                    f"({effective_table_total:g})"
                )

    return info


def validate_grant_proposal(
    ws: Workspace,
    *,
    stage: str | None = None,
    strict: bool = False,
    packs_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Declarative generic grant proposal validator (sections, work packages, budget sum, risks)."""
    rules = _load_pack_rules_safe(ws, "grant-proposal", packs_dir=packs_dir)
    cfg = ws.load_config()
    norm_stage = (stage or "").strip().lower().replace("_", "-") or None

    errors: list[str] = []
    warnings: list[str] = []
    results: list[dict[str, Any]] = []
    checks: dict[str, Any] = {"stage": norm_stage}

    cands = tuple(
        _get_nested(rules, "document_candidates", [])
        or (
            "outputs/drafts/grant-proposal.md",
            "outputs/grant-proposal.md",
            "outputs/drafts/proposal.md",
        )
    )
    doc_path = _locate_document(ws, ("grant_proposal", "proposal"), cands)

    if doc_path is None:
        # Still validate workspace budget config even before the Markdown draft is written
        checks["budget"] = _check_grant_budget(
            None, rules, cfg.pack_config, errors, locale=cfg.locale
        )
        msg = "Grant proposal document (outputs/drafts/grant-proposal.md) not found"
        if norm_stage in {"budget-timeline", "review", "submission-ready"} or strict:
            errors.append(msg)
        else:
            warnings.append(msg)
        checks["document_found"] = False
        return _finalize_result(errors, warnings, checks, strict=strict)

    md_text = read_text_utf8(doc_path)
    secs = parse_markdown_sections(md_text, max_level=3)
    checks["document_found"] = True
    checks["file"] = str(doc_path)

    # 1. Required sections (stage-aware)
    _check_required_sections(
        secs,
        rules.get("required_sections", []),
        md_text=md_text,
        stage=norm_stage,
        errors=errors,
        results=results,
    )

    # 2. Work packages & budget validation (when applicable to stage)
    if norm_stage in {None, "budget-timeline", "review", "submission-ready"}:
        checks["work_plan"] = _check_grant_work_plan(
            secs, rules, cfg.pack_config, errors, warnings, locale=cfg.locale
        )
        checks["budget"] = _check_grant_budget(
            secs, rules, cfg.pack_config, errors, locale=cfg.locale
        )
    else:
        checks["budget"] = _check_grant_budget(
            None, rules, cfg.pack_config, errors, locale=cfg.locale
        )

    # 3. Citations, placeholders, relative links
    if norm_stage not in {"concept"}:
        checks["citations"] = _check_citations_and_references(
            secs, rules, ws, citation_mode="author-year", errors=errors, warnings=warnings
        )
    checks["placeholders"] = _check_placeholders(md_text, rules, errors)
    checks["relative_links"] = _check_relative_links(md_text, errors)
    checks["sections"] = results
    return _finalize_result(errors, warnings, checks, strict=strict)


__all__ = [
    "DEFAULT_PLACEHOLDER_PATTERNS",
    "validate_grant_proposal",
    "validate_imrad_article",
    "validate_prisma_review",
    "validate_thesis_workspace",
]
