"""CSL-JSON, BibTeX, APA 7, and TÜBİTAK citation exporters & text citation checker."""

from __future__ import annotations

import re
from typing import Any, Literal

from research_intel.core.text import extract_citations, fold_tr, normalize_doi
from research_intel.schemas.catalog import CslAuthor, SourceCatalog, SourceRecord
from research_intel.schemas.common import EvidenceTier, Locale, VerificationStatus

CitationStyle = Literal["tubitak", "apa"]

_CSL_TO_BIBTEX_TYPE: dict[str, str] = {
    "article-journal": "article",
    "paper-conference": "inproceedings",
    "article": "misc",
    "book": "book",
    "chapter": "incollection",
    "thesis": "phdthesis",
    "report": "techreport",
    "dataset": "misc",
    "software": "misc",
    "legislation": "misc",
    "standard": "misc",
    "webpage": "misc",
}


def is_source_blocked(rec: SourceRecord) -> bool:
    """Return True if a source is blocked from citation/export (retracted or unverified)."""
    if rec.evidence_tier == EvidenceTier.RETRACTED_BLOCKED:
        return not rec.verification.allow_retracted_as_subject
    if rec.evidence_tier == EvidenceTier.UNVERIFIED_BLOCKED:
        return True
    if rec.lifecycle_status in {"blocked_retracted", "blocked_unverified"}:
        return not (
            rec.lifecycle_status == "blocked_retracted"
            and rec.verification.allow_retracted_as_subject
        )
    if (
        rec.verification.retraction_status == "retracted"
        and not rec.verification.allow_retracted_as_subject
    ):
        return True
    return rec.verification.status in {
        VerificationStatus.UNVERIFIED,
        VerificationStatus.NOT_FOUND,
        VerificationStatus.RETRACTED_BLOCKED,
    }


def _initials(given: str) -> str:
    parts = [p.strip(" .") for p in re.split(r"[\s-]+", given.strip()) if p.strip(" .")]
    return " ".join(f"{p[0]}." for p in parts if p)


def _format_author_initials(author: CslAuthor) -> str:
    if author.literal:
        return author.literal.strip()
    family = (author.family or "").strip()
    given = (author.given or "").strip()
    if family and given:
        return f"{family}, {_initials(given)}"
    return family or given


_BIB_ESCAPE_MAP: dict[str, str] = {
    "\\": r"{\textbackslash}",
    "{": r"{\textbraceleft}",
    "}": r"{\textbraceright}",
    "&": r"\&",
    "%": r"\%",
    "#": r"\#",
    "$": r"\$",
    "_": r"\_",
    "^": r"{\textasciicircum}",
    "~": r"{\textasciitilde}",
}
_VERBATIM_BIB_FIELDS: frozenset[str] = frozenset({"doi", "url"})


def _bib_escape(value: str) -> str:
    """Escape BibTeX/TeX specials in single pass so braces stay strictly balanced (BUG-14)."""
    cleaned = re.sub(r"[\r\n]+", " ", value)
    return "".join(_BIB_ESCAPE_MAP.get(ch, ch) for ch in cleaned)


def _bib_verbatim(value: str) -> str:
    """Keep verbatim URI/DOI characters (&, %, _, #) intact while neutralizing newlines/braces."""
    cleaned = re.sub(r"[\r\n]+", "", value.strip())
    return cleaned.replace("{", "%7B").replace("}", "%7D")


def _format_author_bibtex(author: CslAuthor) -> str:
    if author.literal:
        return "{" + _bib_escape(author.literal.strip()) + "}"
    family = _bib_escape((author.family or "").strip())
    given = _bib_escape((author.given or "").strip())
    if family and given:
        return f"{family}, {given}"
    return family or given


def extract_year(rec: SourceRecord) -> str:
    """Extract canonical publication year string from CSL ``issued.date-parts``."""
    issued = rec.csl.issued
    if issued and issued.date_parts and issued.date_parts[0]:
        return str(issued.date_parts[0][0])
    return ""


def _effective_doi(rec: SourceRecord) -> str | None:
    return normalize_doi(rec.identifiers.doi or rec.csl.DOI)


def _author_list_formatted(rec: SourceRecord) -> list[str]:
    if not rec.csl.author:
        return []
    return [fmt for a in rec.csl.author if (fmt := _format_author_initials(a))]


def _first_author_sort_token(rec: SourceRecord) -> str:
    if rec.csl.author:
        first = rec.csl.author[0]
        raw = first.family or first.literal or first.given or rec.citekey
    else:
        raw = rec.citekey
    return fold_tr(raw, ascii_fold=True)


def sort_key(rec: SourceRecord) -> tuple[Any, ...]:
    """Deterministic alphabetical (Turkish-folded) + chronological bibliographic sort key."""
    authors = _author_list_formatted(rec)
    first = _first_author_sort_token(rec)
    rest = [fold_tr(a, ascii_fold=True) for a in authors[1:]]
    return (first, len(authors) > 1, rest, extract_year(rec), rec.citekey.casefold())


def _quoted_tr(title: str) -> str:
    cleaned = title.rstrip(".").replace("“", "‘").replace("”", "’")
    cleaned = re.sub(r'"([^"]*)"', r"‘\1’", cleaned)
    return f"“{cleaned}”"


def _join_authors_apa(authors: list[str], *, locale: Locale = "tr") -> str:
    clean = [a.strip() for a in authors if a.strip()]
    if not clean:
        return ""
    conj = " ve " if locale == "tr" else ", & "
    if len(clean) == 1:
        return clean[0]
    if len(clean) == 2 and locale == "en":
        return f"{clean[0]}, & {clean[1]}"
    if len(clean) <= 20:
        return ", ".join(clean[:-1]) + conj + clean[-1]
    return ", ".join(clean[:19]) + ", ... " + clean[-1]


def format_entry_tubitak(rec: SourceRecord) -> str:
    """Format a ``SourceRecord`` in TÜBİTAK 'Bibliyografik Verilerin Düzenlenmesi' style."""
    authors_list = _author_list_formatted(rec)
    authors = ", ".join(authors_list) if authors_list else rec.citekey
    first_author = authors_list[0] if authors_list else authors
    year = extract_year(rec).rstrip(".") or "t.y."
    title = rec.csl.title.strip()
    venue = (rec.csl.container_title or "").strip()
    pages = (rec.csl.page or "").replace("-", "–").strip()
    doi = _effective_doi(rec)
    url = (rec.csl.URL or "").strip()
    ctype = rec.csl.type

    if ctype == "legislation":
        if first_author == title:
            out = f"{title}. {year}." + (f" {venue}." if venue else "")
        elif venue and venue != first_author:
            out = f"{authors}. {year}. {_quoted_tr(title)}, {venue}."
        else:
            out = f"{authors}. {year}. {_quoted_tr(title)}."
        if doi:
            out += f" https://doi.org/{doi}"
        elif url:
            out += f" {url}"
        return out

    if ctype in {"webpage", "dataset", "software", "standard"}:
        out = f"{authors} {year}. {_quoted_tr(title)}"
        if venue:
            out += f", {venue}"
        out += "."
        if doi:
            out += f" https://doi.org/{doi}"
        elif url:
            out += f" {url}"
        return out

    if ctype in {"book", "report"}:
        out = f"{authors} {year}. {_quoted_tr(title)}"
        if venue:
            out += f", {venue}"
        if pages:
            out += f", {pages}"
        out += "."
        if doi:
            out += f" https://doi.org/{doi}"
        elif url:
            out += f" {url}"
        return out

    if ctype == "thesis":
        head = f"{authors} {year}. {_quoted_tr(title)}"
        if venue:
            head += f", {venue}"
        if rec.identifiers.yok_thesis_no:
            return f"{head}. YÖK Ulusal Tez Merkezi (Tez No: {rec.identifiers.yok_thesis_no})."
        return f"{head}."

    head = f"{authors} {year}. {_quoted_tr(title)}"
    if venue:
        head += f", {venue}"
    if ctype == "article-journal":
        vol = str(rec.csl.volume or "").strip()
        iss = str(rec.csl.issue or "").strip()
        if vol:
            head += f", {vol}" + (f" ({iss})" if iss else "")
        elif iss:
            head += f", Sayı {iss}"
    if pages:
        head += f", {pages}"
    head += "."
    if doi:
        return f"{head} https://doi.org/{doi}"
    if url:
        return f"{head} {url}"
    return head


def format_entry_apa(rec: SourceRecord, *, locale: Locale = "tr") -> str:
    """Format a ``SourceRecord`` in APA 7 style (Turkish or English connectors)."""
    authors_list = _author_list_formatted(rec)
    authors_str = _join_authors_apa(authors_list, locale=locale) or rec.citekey
    year = extract_year(rec) or ("t.y." if locale == "tr" else "n.d.")
    raw_title = rec.csl.title.strip()
    title = (
        raw_title
        if raw_title and (raw_title[-1] in ".?!…" or raw_title.endswith(("”", '"')))
        else (f"{raw_title}." if raw_title else "")
    )
    venue = (rec.csl.container_title or "").strip()
    pages_norm = (rec.csl.page or "").replace("-", "–").strip()
    doi = _effective_doi(rec)
    url = (rec.csl.URL or "").strip()
    ctype = rec.csl.type

    parts: list[str] = [f"{authors_str} ({year})."]
    if title:
        parts.append(title)

    if ctype == "article-journal":
        vol = str(rec.csl.volume or "").strip()
        iss = str(rec.csl.issue or "").strip()
        iss_fmt = f"({iss})" if iss else ""
        if vol:
            vol_part = f", {vol}{iss_fmt}"
        elif iss:
            vol_part = f", Sayı {iss}" if locale == "tr" else f", No. {iss}"
        else:
            vol_part = ""
        page_part = f", {pages_norm}" if pages_norm else ""
        detail = f"{venue}{vol_part}{page_part}".lstrip(", ").strip()
        if detail:
            parts.append(f"{detail.rstrip('.')}.")
    elif ctype == "paper-conference":
        pp_label = "ss." if locale == "tr" else "pp."
        pages_part = f" ({pp_label} {pages_norm})" if pages_norm else ""
        detail = f"{venue}{pages_part}".strip()
        if detail:
            parts.append(f"{detail.rstrip('.')}.")
    elif ctype == "thesis":
        if venue:
            parts.append(f"[{venue}].")
        if rec.identifiers.yok_thesis_no:
            parts.append(f"YÖK Ulusal Tez Merkezi (Tez No: {rec.identifiers.yok_thesis_no}).")
    elif venue:
        parts.append(f"{venue.rstrip('.')}.")

    if doi:
        parts.append(f"https://doi.org/{doi}")
    elif url:
        parts.append(url)
    return " ".join(p for p in parts if p)


def to_bibtex_entry(rec: SourceRecord) -> str:
    """Convert a ``SourceRecord`` to a deterministic BibTeX entry string."""
    kind = _CSL_TO_BIBTEX_TYPE.get(rec.csl.type, "misc")
    if kind == "article":
        venue_field = "journal"
    elif kind in {"inproceedings", "incollection"}:
        venue_field = "booktitle"
    elif kind == "book":
        venue_field = "publisher"
    elif kind == "phdthesis":
        venue_field = "school"
    elif kind == "techreport":
        venue_field = "institution"
    else:
        venue_field = "howpublished"

    authors = " and ".join(
        fmt for a in (rec.csl.author or []) if (fmt := _format_author_bibtex(a))
    )
    doi = _effective_doi(rec)
    pages = (rec.csl.page or "").replace("–", "--").replace("-", "--").strip()
    pages = re.sub(r"-{3,}", "--", pages)

    preformatted_fields: dict[str, str | None] = {
        "author": authors or None,
        "title": "{" + _bib_escape(rec.csl.title.strip()) + "}",
        "year": extract_year(rec) or None,
        venue_field: (
            _bib_escape(rec.csl.container_title.strip())
            if rec.csl.container_title and rec.csl.container_title.strip()
            else None
        ),
        "volume": (
            _bib_escape(str(rec.csl.volume).strip()) if rec.csl.volume is not None else None
        ),
        "number": (
            _bib_escape(str(rec.csl.issue).strip()) if rec.csl.issue is not None else None
        ),
        "pages": _bib_escape(pages) if pages else None,
        "doi": _bib_verbatim(doi) if doi else None,
        "isbn": (
            _bib_escape((rec.csl.ISBN or rec.identifiers.isbn or "").strip()) or None
        ),
        "url": _bib_verbatim(rec.csl.URL) if (rec.csl.URL and rec.csl.URL.strip()) else None,
        "note": _bib_escape(
            f"Tier: {rec.evidence_tier.value}; Status: {rec.verification.status.value}"
        ),
    }
    body = ",\n".join(
        f"  {k} = {{{v}}}" for k, v in preformatted_fields.items() if v
    )
    return f"@{kind}{{{rec.citekey},\n{body}\n}}\n"


def _select_sources(
    catalog: SourceCatalog,
    *,
    include_blocked: bool = False,
    citekeys: set[str] | None = None,
) -> list[SourceRecord]:
    selected: list[SourceRecord] = []
    for rec in catalog.sources:
        if not include_blocked and is_source_blocked(rec):
            continue
        if citekeys is not None and rec.citekey not in citekeys and rec.source_id not in citekeys:
            continue
        selected.append(rec)
    selected.sort(key=sort_key)
    return selected


def export_bibtex(catalog: SourceCatalog, *, include_blocked: bool = False) -> str:
    """Export ``sources/catalog.json`` to a deterministic BibTeX string."""
    selected = _select_sources(catalog, include_blocked=include_blocked)
    header = (
        "% Generated deterministically by research-intel from sources/catalog.json. "
        "Do not edit manually.\n\n"
    )
    if not selected:
        return header
    return header + "\n".join(to_bibtex_entry(rec) for rec in selected)


def export_csl_json(
    catalog: SourceCatalog, *, include_blocked: bool = False
) -> list[dict[str, Any]]:
    """Export ``sources/catalog.json`` as a standard CSL-JSON array."""
    selected = _select_sources(catalog, include_blocked=include_blocked)
    items: list[dict[str, Any]] = []
    for rec in selected:
        item = rec.csl.model_dump(mode="json", by_alias=True)
        item["id"] = rec.citekey
        doi = _effective_doi(rec)
        if doi and not item.get("DOI"):
            item["DOI"] = doi
        items.append(item)
    return items


def format_citations(
    catalog: SourceCatalog,
    *,
    style: CitationStyle = "tubitak",
    locale: Locale = "tr",
    citekeys: set[str] | None = None,
    include_blocked: bool = False,
) -> list[str]:
    """Return sorted formatted reference entries in ``tubitak`` or ``apa`` style."""
    if style not in {"tubitak", "apa"}:
        raise ValueError(f"Unsupported citation style {style!r}; expected 'tubitak' or 'apa'.")
    selected = _select_sources(catalog, include_blocked=include_blocked, citekeys=citekeys)
    if style == "apa":
        return [format_entry_apa(rec, locale=locale) for rec in selected]
    return [format_entry_tubitak(rec) for rec in selected]


def _normalize_aliases(
    institution_aliases: dict[str, list[str]] | dict[str, str] | None,
) -> dict[str, str]:
    if not institution_aliases:
        return {}
    lookup: dict[str, str] = {}
    for key, val in institution_aliases.items():
        if isinstance(val, str):
            lookup[fold_tr(key, ascii_fold=False)] = fold_tr(val, ascii_fold=False)
        else:
            canonical = fold_tr(key, ascii_fold=False)
            lookup[canonical] = canonical
            for alias in val:
                lookup[fold_tr(alias, ascii_fold=False)] = canonical
    return lookup


def source_citation_keys(
    rec: SourceRecord,
    *,
    institution_aliases: dict[str, list[str]] | dict[str, str] | None = None,
) -> set[tuple[str, str]]:
    """Compute all normalized ``(author_or_institution_key, year)`` keys for a source."""
    aliases = _normalize_aliases(institution_aliases)
    year = extract_year(rec)
    year_variants = {year} if year else {"t.y.", "n.d."}

    raw_names: list[str] = []
    if rec.csl.author:
        first = rec.csl.author[0]
        if first.family:
            raw_names.append(first.family)
        if first.literal:
            raw_names.append(first.literal)
    raw_names.append(re.sub(r"\d{4}[a-z]?$", "", rec.citekey))
    if rec.csl.type == "legislation":
        m = re.match(r"^\s*(\d{4})\b", rec.csl.title)
        if m:
            raw_names.append(m.group(1))

    author_keys: set[str] = set()
    for name in raw_names:
        folded = fold_tr(name.strip(), ascii_fold=False)
        if not folded:
            continue
        author_keys.add(folded)
        if folded in aliases:
            author_keys.add(aliases[folded])
        first_word = folded.split()[0]
        author_keys.add(first_word)
        if first_word in aliases:
            author_keys.add(aliases[first_word])

    return {(akey, yr) for akey in author_keys for yr in year_variants if akey and yr}


def _tr_word_pattern(word: str) -> str:
    pieces: list[str] = []
    for ch in word:
        if ch in {"i", "İ"}:
            pieces.append("[iİ]")
        elif ch in {"ı", "I"}:
            pieces.append("[ıI]")
        else:
            pieces.append(re.escape(ch))
    return "".join(pieces)


def _tr_capitalize(text: str) -> str:
    """Turkish-aware capitalization ('i' -> 'İ', 'ı' -> 'I') preventing İ->I->ı corruption."""
    if not text:
        return text
    first = text[0]
    if first == "i":
        return "İ" + text[1:]
    if first == "ı":
        return "I" + text[1:]
    return first.upper() + text[1:]


def _prepare_citation_text(
    text: str,
    institution_aliases: dict[str, list[str]] | dict[str, str] | None,
) -> str:
    """Rewrite narrative multi-word institutional aliases before ``(YEAR)`` for clean extraction."""
    aliases = _normalize_aliases(institution_aliases)
    if not aliases:
        return text
    # Sort longest multi-word phrases first so sub-phrases don't preempt full names
    multi_word = sorted(
        ((phrase, canon) for phrase, canon in aliases.items() if " " in phrase),
        key=lambda item: len(item[0]),
        reverse=True,
    )
    if not multi_word:
        return text

    out = text
    for phrase, canon in multi_word:
        words = [_tr_word_pattern(w) for w in phrase.split()]
        pattern = re.compile(
            r"\b"
            + r"\s+".join(words)
            + r"(?:['’][a-zçğıöşü]+)?(?=\s*\((?:(?:18|19|20)\d{2}[a-z]?|t\.y\.|n\.d\.)\))",
            re.IGNORECASE,
        )
        token = _tr_capitalize(canon)
        out = pattern.sub(token, out)
    return out


def match_cited_sources(
    text: str,
    catalog: SourceCatalog,
    *,
    institution_aliases: dict[str, list[str]] | dict[str, str] | None = None,
    include_blocked: bool = False,
) -> list[SourceRecord]:
    """Return sorted ``SourceRecord`` objects cited in ``text``."""
    prepared = _prepare_citation_text(text, institution_aliases)
    cited = extract_citations(prepared, institution_aliases=institution_aliases)
    matched: list[SourceRecord] = []
    for rec in catalog.sources:
        if not include_blocked and is_source_blocked(rec):
            continue
        keys = source_citation_keys(rec, institution_aliases=institution_aliases)
        if keys & cited:
            matched.append(rec)
    matched.sort(key=sort_key)
    return matched


def check_citations(
    text: str,
    catalog: SourceCatalog,
    *,
    institution_aliases: dict[str, list[str]] | dict[str, str] | None = None,
) -> dict[str, Any]:
    """Cross-check inline citations in ``text`` against ``sources/catalog.json``."""
    prepared = _prepare_citation_text(text, institution_aliases)
    cited = extract_citations(prepared, institution_aliases=institution_aliases)

    matched_source_ids: list[str] = []
    blocked_citations: list[dict[str, Any]] = []
    matched_pairs: set[tuple[str, str]] = set()
    uncited_source_ids: list[str] = []

    for rec in catalog.sources:
        keys = source_citation_keys(rec, institution_aliases=institution_aliases)
        overlap = keys & cited
        if overlap:
            matched_pairs.update(overlap)
            if is_source_blocked(rec):
                blocked_citations.append(
                    {
                        "source_id": rec.source_id,
                        "citekey": rec.citekey,
                        "evidence_tier": rec.evidence_tier.value,
                        "retraction_status": rec.verification.retraction_status,
                    }
                )
            else:
                matched_source_ids.append(rec.source_id)
        elif not is_source_blocked(rec):
            uncited_source_ids.append(rec.source_id)

    uncataloged = sorted(cited - matched_pairs)
    return {
        "ok": len(uncataloged) == 0 and len(blocked_citations) == 0,
        "cited_count": len(cited),
        "matched_sources": sorted(matched_source_ids),
        "uncataloged_citations": [{"author": a, "year": y} for a, y in uncataloged],
        "blocked_citations": blocked_citations,
        "uncited_sources": sorted(uncited_source_ids),
    }
