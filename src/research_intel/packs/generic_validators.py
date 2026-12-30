"""Reusable declarative Domain Pack validators (Phase 2A: PRISMA, IMRaD, Thesis, Grant).

All four public entry points match ``research_intel.packs.runner.validate_active_pack``'s
exact callable contract::

    validator(ws, *, stage=None, strict=False, packs_dir=None) -> dict[str, Any]

Every rule threshold, section alias, style profile, and arithmetic invariant is loaded
declaratively from the active pack's ``rules/*.json`` so adding or switching packs
requires zero edits to the core engine.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from research_intel.core.security import resolve_safe_path
from research_intel.core.text import (
    extract_citations,
    fold_tr,
    norm_words,
    normalize_doi,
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
        root = pack_root(pack_id, packs_dir=packs_dir, workspace_root=ws.root)
        candidate = resolve_safe_path(root, requested_rules)
        if candidate.is_file():
            return load_pack_rules(
                pack_id, requested_rules, packs_dir=packs_dir, workspace_root=ws.root
            )
        # Workspace.init_workspace defaults unknown packs to rules/<pack_id>.json;
        # fall back transparently to pack.json's declared default_rules.
        if requested_rules == f"rules/{pack_id}.json":
            return load_pack_rules(pack_id, None, packs_dir=packs_dir, workspace_root=ws.root)
        raise FileNotFoundError(
            f"Configured rules_file {requested_rules!r} not found in pack {pack_id!r}"
        )

    return load_pack_rules(pack_id, None, packs_dir=packs_dir, workspace_root=ws.root)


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


# ---------------------------------------------------------------------------
# Backward-compatible facade delegations (keep ALLOWED_VALIDATOR_ENTRY_POINTS intact)
# ---------------------------------------------------------------------------


def _extract_prisma_counts_from_md(
    md_text: str,
    *,
    locale: str | None = None,
) -> dict[str, int] | None:
    from research_intel.packs.val_literature_review import (
        _extract_prisma_counts_from_md as _impl,
    )

    return _impl(md_text, locale=locale)


def _flatten_dual_branch_prisma_counts(dual: dict[str, Any]) -> dict[str, int]:
    from research_intel.packs.val_literature_review import (
        _flatten_dual_branch_prisma_counts as _impl,
    )

    return _impl(dual)


def _validate_prisma_counts(
    counts: dict[str, Any],
    errors: list[str],
    *,
    source_label: str,
) -> dict[str, Any]:
    from research_intel.packs.val_literature_review import (
        _validate_prisma_counts as _impl,
    )

    return _impl(counts, errors, source_label=source_label)


def validate_prisma_review(
    ws: Workspace,
    *,
    stage: str | None = None,
    strict: bool = False,
    packs_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Declarative PRISMA 2020 systematic literature review validator."""
    from research_intel.packs.val_literature_review import (
        validate_prisma_review as _impl,
    )

    return _impl(ws, stage=stage, strict=strict, packs_dir=packs_dir)


def validate_imrad_article(
    ws: Workspace,
    *,
    stage: str | None = None,
    strict: bool = False,
    packs_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Declarative IMRaD journal article validator supporting apa7, ieee, and vancouver."""
    from research_intel.packs.val_journal_article import (
        validate_imrad_article as _impl,
    )

    return _impl(ws, stage=stage, strict=strict, packs_dir=packs_dir)


def validate_thesis_workspace(
    ws: Workspace,
    *,
    stage: str | None = None,
    strict: bool = False,
    packs_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Declarative graduate thesis validator (chapter structure + bilingual TR/EN abstracts)."""
    from research_intel.packs.val_thesis import (
        validate_thesis_workspace as _impl,
    )

    return _impl(ws, stage=stage, strict=strict, packs_dir=packs_dir)


def _check_grant_work_plan(
    secs: dict[str, str],
    rules: dict[str, Any],
    pack_config: dict[str, Any],
    errors: list[str],
    warnings: list[str],
    *,
    locale: str | None = None,
) -> dict[str, Any]:
    from research_intel.packs.val_grant_proposal import (
        _check_grant_work_plan as _impl,
    )

    return _impl(secs, rules, pack_config, errors, warnings, locale=locale)


def _check_grant_budget(
    secs: dict[str, str] | None,
    rules: dict[str, Any],
    pack_config: dict[str, Any],
    errors: list[str],
    *,
    locale: str | None = None,
) -> dict[str, Any]:
    from research_intel.packs.val_grant_proposal import (
        _check_grant_budget as _impl,
    )

    return _impl(secs, rules, pack_config, errors, locale=locale)


def validate_grant_proposal(
    ws: Workspace,
    *,
    stage: str | None = None,
    strict: bool = False,
    packs_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Declarative generic grant proposal validator (sections, work packages, budget sum, risks)."""
    from research_intel.packs.val_grant_proposal import (
        validate_grant_proposal as _impl,
    )

    return _impl(ws, stage=stage, strict=strict, packs_dir=packs_dir)


__all__ = [
    "DEFAULT_PLACEHOLDER_PATTERNS",
    "validate_grant_proposal",
    "validate_imrad_article",
    "validate_prisma_review",
    "validate_thesis_workspace",
]
