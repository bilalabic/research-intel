"""Layer A multi-source bibliographic reconciliation, Preprint->VoR resolution, and doi.org check.

Implements ADR-009 & BUG-03 fix:
- Distinguishes true ``doi.org`` 404 / ``responseCode != 1`` (``False`` -> fabricated/unresolvable)
  from transient network/timeout/5xx failures (``None`` -> ``TRANSIENT_ERROR``, NEVER ``CONFLICT``).
- Exact token/subsequence author matching using ``core.text.fold_tr`` & ``norm_words``.
- Preprint -> Version of Record (VoR) resolution via Crossref ``is-preprint-of``/``has-preprint``,
  OpenAlex ``locations``, and arXiv ``<arxiv:doi>``.
"""

from __future__ import annotations

import re
import unicodedata
import urllib.parse
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from research_intel.core.text import fold_tr, norm_words, text_similarity
from research_intel.discovery import arxiv, crossref, europe_pmc, openalex
from research_intel.discovery.http_client import (
    AcademicHttpClient,
    FetchResult,
    ProviderRecord,
    clean_doi_for_schema,
    clean_openalex_id,
    get_openalex_api_key,
    normalize_doi_strict,
)
from research_intel.schemas.catalog import AuthoritySource, VorStatus
from research_intel.schemas.common import CliMessage, VerificationStatus

TITLE_MATCH_THRESHOLD = 0.90
DOI_HANDLES_API = "https://doi.org/api/handles"
_ARXIV_DOI_RE = re.compile(r"^10\.48550/arxiv\.(.+)$", re.IGNORECASE)
_ARXIV_VERSION_RE = re.compile(r"v[0-9]+$", re.IGNORECASE)
_ZENODO_DOI_RE = re.compile(r"^10\.5281/zenodo\.(\d+)$", re.IGNORECASE)
_ZENODO_URL_ID_RE = re.compile(r"zenodo\.org/records?/(\d+)", re.IGNORECASE)
_ZENODO_MAX_ID_PROXIMITY = 5
_TR_DIACRITIC_RE = re.compile(r"[çğıİöşüÇĞÖŞÜ]")
_TR_UNIQUE_DIACRITIC_RE = re.compile(r"[ğĞşŞıİ]")
_DE_FR_SIGNAL_WORDS: frozenset[str] = frozenset(
    {
        "der",
        "die",
        "das",
        "und",
        "uber",
        "fur",
        "mit",
        "ein",
        "eine",
        "des",
        "les",
        "une",
        "pour",
        "dans",
        "sur",
        "avec",
        "etude",
        "zur",
        "von",
    }
)
_TR_SIGNAL_WORDS: frozenset[str] = frozenset(
    {
        "ve",
        "bir",
        "ile",
        "icin",
        "uzerine",
        "etkisi",
        "incelenmesi",
        "degerlendirme",
        "arastirma",
        "egitim",
        "ogrenme",
        "ogrenci",
        "ogrencilerin",
        "ogretmen",
        "yuksekogretim",
        "yuksekogretimde",
        "calisma",
        "yontem",
        "turkiye",
        "turkce",
        "dil",
        "yazma",
        "geri",
        "bildirim",
        "bildirimin",
        "modelleri",
        "modellerinin",
        "becerileri",
        "becerilerine",
        "iliskin",
        "gorusleri",
        "analizi",
        "kullanimi",
        "destekli",
        "tabanli",
        "sureci",
        "bicimlendirici",
        "buyuk",
        "yapay",
        "zeka",
        "dergi",
        "sistematik",
        "literatur",
        "alanyazin",
        "taramasi",
        "meta",
        "performansi",
        "basarimi",
        "duzenlemeli",
    }
)
_EN_SIGNAL_WORDS: frozenset[str] = frozenset(
    {
        "the",
        "of",
        "in",
        "on",
        "for",
        "and",
        "with",
        "from",
        "to",
        "an",
        "using",
        "based",
        "study",
        "effect",
        "effects",
        "impact",
        "analysis",
        "review",
        "systematic",
        "higher",
        "education",
        "writing",
        "academic",
        "learning",
        "students",
        "student",
        "feedback",
        "formative",
        "language",
        "large",
        "models",
        "model",
        "evaluation",
        "approach",
        "investigation",
        "exploring",
        "examining",
        "towards",
        "toward",
        "artificial",
        "intelligence",
        "self",
        "regulated",
        "skills",
        "performance",
        "assisted",
        "enhancing",
        "improving",
        "perception",
        "perceptions",
        "teachers",
    }
)
_HANDLE_NOT_FOUND_CODES: frozenset[int] = frozenset({100, 200})


def _strip_arxiv_version(arxiv_id: str | None) -> str | None:
    if not arxiv_id:
        return None
    norm = arxiv.normalize_arxiv_id(arxiv_id) or arxiv_id.strip()
    return _ARXIV_VERSION_RE.sub("", norm).lower() if norm else None


def _is_preprint_doi(doi: str | None) -> bool:
    if not doi:
        return False
    low = doi.lower()
    return low.startswith(
        (
            "10.48550/arxiv.",
            "10.1101/",
            "10.21203/",
            "10.31219/",
            "10.31234/",
            "10.2139/ssrn.",
            "10.20944/preprints",
            "10.26434/chemrxiv",
            "10.31222/osf.io/",
        )
    )


def _is_arxiv_only_record(rec: ProviderRecord) -> bool:
    doi = clean_doi_for_schema(rec.doi)
    has_non_preprint_doi = bool(doi and not _is_preprint_doi(doi))
    if has_non_preprint_doi:
        return False
    if rec.provider == "arxiv":
        return True
    if doi and _ARXIV_DOI_RE.match(doi):
        return True
    if rec.venue and "arxiv" in rec.venue.lower():
        return True
    if rec.arxiv_id and not doi and (rec.is_preprint or rec.vor_status != "vor"):
        return True
    return False


def _are_linked_preprint_vor(a: ProviderRecord, b: ProviderRecord) -> bool:
    doi_a = clean_doi_for_schema(a.doi)
    doi_b = clean_doi_for_schema(b.doi)
    vor_a = clean_doi_for_schema(a.vor_doi)
    vor_b = clean_doi_for_schema(b.vor_doi)
    pre_a = {d for x in a.preprint_dois if (d := clean_doi_for_schema(x))}
    pre_b = {d for x in b.preprint_dois if (d := clean_doi_for_schema(x))}
    if doi_a and doi_b and doi_a == doi_b:
        return True
    if doi_a and (vor_b == doi_a or doi_a in pre_b):
        return True
    if doi_b and (vor_a == doi_b or doi_b in pre_a):
        return True
    if vor_a and vor_b and vor_a == vor_b:
        return True
    arx_a = _strip_arxiv_version(a.arxiv_id)
    arx_b = _strip_arxiv_version(b.arxiv_id)
    if arx_a and arx_b and arx_a == arx_b:
        return True
    return False


def _is_linked_preprint_vor_doi(
    queried_doi: str,
    rec: ProviderRecord,
    all_records: Sequence[ProviderRecord],
    *,
    crossref_raw: dict[str, Any] | None = None,
    openalex_raw: dict[str, Any] | None = None,
    queried_arxiv_id: str | None = None,
) -> bool:
    """Return True when ``queried_doi`` (preprint) and ``rec.doi`` (VoR) are linked versions."""
    q_doi = clean_doi_for_schema(queried_doi)
    r_doi = clean_doi_for_schema(rec.doi)
    if not q_doi or not r_doi or q_doi == r_doi:
        return False

    rec_pre = {d for x in rec.preprint_dois if (d := clean_doi_for_schema(x))}
    if q_doi in rec_pre or clean_doi_for_schema(rec.vor_doi) == q_doi:
        return True

    q_arx = _strip_arxiv_version(queried_arxiv_id)
    if q_arx is None:
        m_arx = _ARXIV_DOI_RE.match(q_doi)
        if m_arx:
            q_arx = _strip_arxiv_version(m_arx.group(1))
    r_arx = _strip_arxiv_version(rec.arxiv_id)
    if q_arx and r_arx and q_arx == r_arx:
        return True

    for other in all_records:
        if other is rec:
            continue
        other_doi = clean_doi_for_schema(other.doi)
        other_arx = _strip_arxiv_version(other.arxiv_id)
        if (other_doi == q_doi or (q_arx and other_arx and other_arx == q_arx)) and (
            _are_linked_preprint_vor(other, rec)
        ):
            return True

    cr_msg = _unwrap_crossref_message(crossref_raw)
    if cr_msg is not None:
        raw_rel = cr_msg.get("relation")
        if isinstance(raw_rel, dict):
            linked: set[str] = set()
            cr_d = clean_doi_for_schema(cr_msg.get("DOI"))
            if cr_d:
                linked.add(cr_d)
            for rel_key in ("is-preprint-of", "has-preprint"):
                entries = raw_rel.get(rel_key)
                if isinstance(entries, list):
                    for entry in entries:
                        if isinstance(entry, dict):
                            rd = clean_doi_for_schema(entry.get("id"))
                            if rd:
                                linked.add(rd)
            if q_doi in linked and r_doi in linked:
                return True

    if isinstance(openalex_raw, dict):
        oa_linked: set[str] = set()
        raw_ids = openalex_raw.get("ids")
        ids_obj: dict[str, Any] = raw_ids if isinstance(raw_ids, dict) else {}
        for cand in (openalex_raw.get("doi"), ids_obj.get("doi")):
            cd = clean_doi_for_schema(str(cand) if cand else None)
            if cd:
                oa_linked.add(cd)
        raw_locs = openalex_raw.get("locations")
        if isinstance(raw_locs, list):
            for loc in raw_locs:
                if not isinstance(loc, dict):
                    continue
                ld = clean_doi_for_schema(loc.get("doi"))
                if ld:
                    oa_linked.add(ld)
                for u_key in ("landing_page_url", "pdf_url"):
                    u_val = loc.get(u_key)
                    if isinstance(u_val, str) and q_doi in u_val.lower():
                        oa_linked.add(q_doi)
        if q_doi in oa_linked and r_doi in oa_linked:
            return True

    return False


def _first_author_token(rec: ProviderRecord) -> str | None:
    if not rec.authors:
        return None
    first = rec.authors[0]
    if first.family and first.family.strip():
        return first.family.strip()
    if first.literal and first.literal.strip():
        return first.literal.strip()
    return None


def _unwrap_crossref_message(raw: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    msg = raw.get("message")
    if isinstance(msg, dict):
        return msg
    return raw


def _extract_string_list(val: Any) -> list[str]:
    out: list[str] = []
    if isinstance(val, str):
        s = val.strip()
        if s:
            out.append(s)
    elif isinstance(val, list):
        for item in val:
            if isinstance(item, str) and item.strip():
                out.append(item.strip())
    return out


def _extract_crossref_alt_titles(crossref_raw: dict[str, Any] | None) -> list[str]:
    msg = _unwrap_crossref_message(crossref_raw)
    if not msg:
        return []
    titles: list[str] = []
    primary_titles = _extract_string_list(msg.get("title"))
    subtitles = _extract_string_list(msg.get("subtitle"))
    for key in (
        "title",
        "original-title",
        "original_title",
        "subtitle",
        "short-title",
        "translated-title",
    ):
        for t in _extract_string_list(msg.get(key)):
            if t not in titles:
                titles.append(t)
    for t in primary_titles:
        for sub in subtitles:
            combined = f"{t}: {sub}"
            if combined not in titles:
                titles.append(combined)
    return titles


def _extract_openalex_alt_titles(openalex_raw: dict[str, Any] | None) -> list[str]:
    if not isinstance(openalex_raw, dict):
        return []
    titles: list[str] = []
    for key in ("title", "display_name", "original_title", "alternate_titles", "subtitle"):
        for t in _extract_string_list(openalex_raw.get(key)):
            if t not in titles:
                titles.append(t)
    return titles


def _extract_raw_authors_titles_year(
    raw: dict[str, Any] | None,
) -> tuple[list[str], list[str], int | None]:
    if not isinstance(raw, dict):
        return [], [], None
    msg = _unwrap_crossref_message(raw)
    if msg is not None and (
        "author" in msg or "DOI" in msg or "relation" in msg or "original-title" in msg
    ):
        authors: list[str] = []
        for a in msg.get("author") or []:
            if not isinstance(a, dict):
                continue
            fam = str(a.get("family") or "").strip()
            giv = str(a.get("given") or "").strip()
            lit = str(a.get("name") or a.get("literal") or "").strip()
            cr_name = f"{giv} {fam}".strip() if (giv or fam) else lit
            if cr_name:
                authors.append(cr_name)
        year: int | None = None
        for yk in ("published-print", "published-online", "issued", "published", "created"):
            yv = msg.get(yk)
            if isinstance(yv, dict):
                dp = yv.get("date-parts")
                if isinstance(dp, list) and dp and isinstance(dp[0], list) and dp[0]:
                    first = dp[0][0]
                    if isinstance(first, int):
                        year = first
                        break
                    if isinstance(first, str) and first.isdigit():
                        year = int(first)
                        break
        return authors, _extract_crossref_alt_titles(msg), year

    # OpenAlex raw work dict
    oa_authors: list[str] = []
    for auth in raw.get("authorships") or []:
        if not isinstance(auth, dict):
            continue
        raw_author = auth.get("author")
        author_obj: dict[str, Any] = raw_author if isinstance(raw_author, dict) else {}
        oa_name: Any = author_obj.get("display_name") or auth.get("raw_author_name")
        if isinstance(oa_name, str) and oa_name.strip():
            oa_authors.append(oa_name.strip())
    oa_year = raw.get("publication_year")
    if isinstance(oa_year, str) and oa_year.isdigit():
        oa_year = int(oa_year)
    elif not isinstance(oa_year, int):
        oa_year = None
    return oa_authors, _extract_openalex_alt_titles(raw), oa_year


def _title_language_hint(title: str, lang_hint: str | None = None) -> str:
    """Heuristically classify a title as 'tr', 'en', or 'other' for TR<->EN detection."""
    cleaned = unicodedata.normalize("NFC", title.strip())
    if not cleaned:
        return "other"
    tokens = set(norm_words(cleaned).split())
    tr_hits = len(tokens & _TR_SIGNAL_WORDS)
    en_hits = len(tokens & _EN_SIGNAL_WORDS)
    de_fr_hits = len(tokens & _DE_FR_SIGNAL_WORDS)
    has_tr_unique = bool(_TR_UNIQUE_DIACRITIC_RE.search(cleaned))
    has_tr_diacritics = bool(_TR_DIACRITIC_RE.search(cleaned))

    if has_tr_unique and tr_hits >= 1:
        return "tr"
    if has_tr_diacritics and tr_hits >= 1 and de_fr_hits == 0:
        return "tr"
    if tr_hits >= 2 and tr_hits > en_hits and de_fr_hits == 0:
        return "tr"
    # Only Turkish-unique diacritics (ğ/ş/ı/İ) qualify without TR signal words — never German ö/ü!
    if has_tr_unique and en_hits == 0 and de_fr_hits == 0:
        return "tr"
    if en_hits >= 2 and en_hits > tr_hits and not has_tr_unique:
        return "en"
    if lang_hint:
        norm_lang = fold_tr(lang_hint, ascii_fold=True)
        if norm_lang in ("tr", "tur", "turkish", "turkce") and en_hits <= 1 and de_fr_hits == 0:
            return "tr"
        if norm_lang in ("en", "eng", "english") and not has_tr_unique and tr_hits == 0:
            return "en"
    if en_hits >= 1 and tr_hits == 0 and not has_tr_unique and de_fr_hits == 0:
        return "en"
    if tr_hits >= 1 and en_hits == 0 and de_fr_hits == 0:
        return "tr"
    return "other"


def _looks_cross_language_pair(
    title_a: str,
    title_b: str,
    rec_lang: str | None = None,
) -> bool:
    """Return True when two titles appear to be a cross-language TR<->EN pair."""
    nfc_a = unicodedata.normalize("NFC", title_a)
    nfc_b = unicodedata.normalize("NFC", title_b)
    lang_a = _title_language_hint(nfc_a)
    lang_b = _title_language_hint(nfc_b, rec_lang)
    if (lang_a == "tr" and lang_b == "en") or (lang_a == "en" and lang_b == "tr"):
        return True
    # Also accept Turkish title paired with non-Turkish ASCII title when provider lang is en/tr
    if lang_a == "tr" and not _TR_UNIQUE_DIACRITIC_RE.search(nfc_b) and lang_b != "tr":
        return bool(set(norm_words(nfc_b).split()) & _EN_SIGNAL_WORDS)
    if lang_b == "tr" and not _TR_UNIQUE_DIACRITIC_RE.search(nfc_a) and lang_a != "tr":
        return bool(set(norm_words(nfc_a).split()) & _EN_SIGNAL_WORDS)
    return False


def _authors_overlap(authors_a: Sequence[str], authors_b: Sequence[str]) -> bool:
    if not authors_a or not authors_b:
        return False
    for name in authors_a:
        tokens = norm_words(name).split()
        if not tokens:
            continue
        # Match full name or surname
        if author_matches(name, authors_b) or author_matches(tokens[-1], authors_b):
            return True
    return False


def _are_linked_zenodo_dois(
    doi_a: str | None,
    doi_b: str | None,
    crossref_raw: dict[str, Any] | None = None,
    openalex_raw: dict[str, Any] | None = None,
    *,
    rec_a: ProviderRecord | None = None,
    rec_b: ProviderRecord | None = None,
    query_author: str | None = None,
    query_title: str | None = None,
    query_year: int | None = None,
) -> bool:
    """Recognize linked Zenodo version-vs-concept DOIs (``10.5281/zenodo.<id>``)."""
    d_a = clean_doi_for_schema(doi_a)
    d_b = clean_doi_for_schema(doi_b)
    if not d_a or not d_b:
        return False
    m_a = _ZENODO_DOI_RE.match(d_a)
    m_b = _ZENODO_DOI_RE.match(d_b)
    if not m_a or not m_b:
        return False
    if d_a == d_b:
        return True

    id_a = int(m_a.group(1))
    id_b = int(m_b.group(1))

    # 1. Explicit Crossref relation.is-version-of / has-version / is-identical-to
    cr_msg = _unwrap_crossref_message(crossref_raw)
    if cr_msg is not None:
        cr_linked: set[str] = set()
        cr_doi = clean_doi_for_schema(cr_msg.get("DOI"))
        if cr_doi:
            cr_linked.add(cr_doi)
        relation = cr_msg.get("relation")
        if isinstance(relation, dict):
            for rel_key in ("is-version-of", "has-version", "is-identical-to"):
                entries = relation.get(rel_key)
                if not isinstance(entries, list):
                    continue
                for entry in entries:
                    if not isinstance(entry, dict):
                        continue
                    rel_doi = clean_doi_for_schema(entry.get("id"))
                    if rel_doi:
                        cr_linked.add(rel_doi)
        if d_a in cr_linked and d_b in cr_linked:
            return True

    # 2. Explicit OpenAlex ids / locations carrying both Zenodo DOIs or record IDs
    if isinstance(openalex_raw, dict):
        oa_zenodo_ids: set[int] = set()
        raw_ids = openalex_raw.get("ids")
        ids_obj: dict[str, Any] = raw_ids if isinstance(raw_ids, dict) else {}
        for raw_doi in (openalex_raw.get("doi"), ids_obj.get("doi")):
            norm = clean_doi_for_schema(str(raw_doi) if raw_doi else None)
            if norm and (zm := _ZENODO_DOI_RE.match(norm)):
                oa_zenodo_ids.add(int(zm.group(1)))
        loc_candidates: list[Any] = []
        for lk in ("primary_location", "best_oa_location"):
            if isinstance(openalex_raw.get(lk), dict):
                loc_candidates.append(openalex_raw[lk])
        if isinstance(openalex_raw.get("locations"), list):
            loc_candidates.extend(openalex_raw["locations"])
        for loc in loc_candidates:
            if not isinstance(loc, dict):
                continue
            loc_doi = clean_doi_for_schema(loc.get("doi"))
            if loc_doi and (zm := _ZENODO_DOI_RE.match(loc_doi)):
                oa_zenodo_ids.add(int(zm.group(1)))
            for url_key in ("landing_page_url", "pdf_url"):
                u_val = loc.get(url_key)
                if isinstance(u_val, str):
                    for zm_url in _ZENODO_URL_ID_RE.finditer(u_val):
                        oa_zenodo_ids.add(int(zm_url.group(1)))
        if id_a in oa_zenodo_ids and id_b in oa_zenodo_ids:
            return True

    # 3. Numeric proximity (concept vs version deposit) + corroborating authors/title
    if abs(id_a - id_b) <= _ZENODO_MAX_ID_PROXIMITY:
        cr_authors, cr_titles, cr_year = _extract_raw_authors_titles_year(crossref_raw)
        oa_authors, oa_titles, oa_year = _extract_raw_authors_titles_year(openalex_raw)

        if rec_a is not None and rec_b is not None:
            left_authors = rec_a.author_display_names()
            left_titles = [rec_a.title]
            left_year = rec_a.year
            right_authors = rec_b.author_display_names()
            right_titles = [rec_b.title]
            right_year = rec_b.year
            if rec_a.provider == "crossref":
                left_titles.extend(t for t in cr_titles if t not in left_titles)
            elif rec_a.provider == "openalex":
                left_titles.extend(t for t in oa_titles if t not in left_titles)
            if rec_b.provider == "crossref":
                right_titles.extend(t for t in cr_titles if t not in right_titles)
            elif rec_b.provider == "openalex":
                right_titles.extend(t for t in oa_titles if t not in right_titles)
        elif rec_b is not None and (query_author or query_title or query_year is not None):
            left_authors = [query_author] if query_author else []
            left_titles = [query_title] if query_title else []
            left_year = query_year
            right_authors = rec_b.author_display_names()
            right_titles = [rec_b.title]
            right_year = rec_b.year
            if rec_b.provider == "crossref":
                right_titles.extend(t for t in cr_titles if t not in right_titles)
            elif rec_b.provider == "openalex":
                right_titles.extend(t for t in oa_titles if t not in right_titles)
        else:
            left_authors, left_titles, left_year = cr_authors, cr_titles, cr_year
            right_authors, right_titles, right_year = oa_authors, oa_titles, oa_year

        authors_ok = _authors_overlap(left_authors, right_authors)
        titles_similar = any(
            text_similarity(ta, tb) >= 0.75 for ta in left_titles for tb in right_titles
        )
        titles_bilingual = any(
            _looks_cross_language_pair(ta, tb) for ta in left_titles for tb in right_titles
        )
        years_ok = (
            left_year is not None and right_year is not None and abs(left_year - right_year) <= 1
        )
        if authors_ok and (titles_similar or (titles_bilingual and years_ok)):
            return True
        if not left_authors or not right_authors:
            if any(text_similarity(ta, tb) >= 0.85 for ta in left_titles for tb in right_titles):
                return True
        if authors_ok and not left_titles and years_ok:
            return True

    return False


def _check_cross_provider_consistency(
    records: Sequence[ProviderRecord],
    *,
    crossref_raw: dict[str, Any] | None = None,
    openalex_raw: dict[str, Any] | None = None,
) -> list[str]:
    """Cross-check retrieved provider records to prevent merging two distinct papers."""
    conflicts: list[str] = []
    n = len(records)
    for i in range(n):
        for j in range(i + 1, n):
            rec_a = records[i]
            rec_b = records[j]
            if _are_linked_preprint_vor(rec_a, rec_b):
                continue
            if _are_linked_zenodo_dois(
                rec_a.doi,
                rec_b.doi,
                crossref_raw,
                openalex_raw,
                rec_a=rec_a,
                rec_b=rec_b,
            ):
                continue

            doi_a = clean_doi_for_schema(rec_a.doi)
            doi_b = clean_doi_for_schema(rec_b.doi)
            if doi_a and doi_b and doi_a != doi_b:
                conflicts.append(
                    f"Cross-provider DOI conflict: {rec_a.provider} ({doi_a}) != "
                    f"{rec_b.provider} ({doi_b})"
                )

            if (
                rec_a.year is not None
                and rec_b.year is not None
                and abs(rec_a.year - rec_b.year) > 1
            ):
                conflicts.append(
                    f"Cross-provider year conflict: {rec_a.provider} ({rec_a.year}) != "
                    f"{rec_b.provider} ({rec_b.year})"
                )

            first_a = _first_author_token(rec_a)
            first_b = _first_author_token(rec_b)
            if first_a and first_b:
                a_matches_b = author_matches(first_a, rec_b.author_display_names())
                b_matches_a = author_matches(first_b, rec_a.author_display_names())
                if not (a_matches_b or b_matches_a):
                    conflicts.append(
                        f"Cross-provider author conflict: {rec_a.provider} ({first_a}) != "
                        f"{rec_b.provider} ({first_b})"
                    )
    return conflicts


def _is_subsequence(needle: list[str], tokens: list[str]) -> bool:
    n = len(needle)
    if n == 0 or n > len(tokens):
        return False
    for idx in range(len(tokens) - n + 1):
        if tokens[idx : idx + n] == needle:
            return True
    return False


def _token_or_initial_match(a: str, b: str) -> bool:
    if a == b:
        return True
    if len(a) == 1 and b.startswith(a):
        return True
    if len(b) == 1 and a.startswith(b):
        return True
    return False


def _given_tokens_match(g1: list[str], g2: list[str]) -> bool:
    if not g1 or not g2:
        return True
    short, long_ = (g1, g2) if len(g1) <= len(g2) else (g2, g1)
    pos = 0
    for tok in short:
        matched = False
        while pos < len(long_):
            if _token_or_initial_match(tok, long_[pos]):
                pos += 1
                matched = True
                break
            pos += 1
        if not matched:
            return False
    return True


def _parse_author_variants(raw: str) -> list[tuple[list[str], list[str]]]:
    """Return candidate ``(given_tokens, family_tokens)`` splits for an author string."""
    stripped = raw.strip()
    if not stripped:
        return []
    if "," in stripped:
        left, right = stripped.split(",", 1)
        fam = norm_words(left).split()
        giv = norm_words(right).split()
        if fam:
            return [(giv, fam)]
    toks = norm_words(stripped).split()
    if not toks:
        return []
    if len(toks) == 1:
        return [([], toks)]

    variants: list[tuple[list[str], list[str]]] = [(toks[:-1], [toks[-1]])]
    # Support nobiliary / multi-word surnames like "Johannes van der Waals"
    if len(toks) >= 3:
        variants.append(([toks[0]], toks[1:]))
    # Support Europe PMC / PubMed "Surname I" / "Surname AB" format (initials at end)
    raw_parts = [p.strip(".,;") for p in stripped.split() if p.strip(".,;")]
    if len(raw_parts) == 2 and len(toks) == 2:
        second_raw = raw_parts[1]
        if len(second_raw) == 1 or (
            1 < len(second_raw) <= 3 and second_raw.isalpha() and second_raw.isupper()
        ):
            variants.append(([ch for ch in toks[1]], [toks[0]]))
    return variants


def author_matches(author: str | None, record_authors: Sequence[str]) -> bool:
    """Check whether ``author`` matches a name (middle initials, inverted, Turkish-folded)."""
    if not author:
        return True
    needle_tokens = norm_words(author).split()
    if not needle_tokens:
        return True
    needle_variants = _parse_author_variants(author)

    for raw_name in record_authors:
        name_tokens = norm_words(raw_name).split()
        if not name_tokens:
            continue
        if len(needle_tokens) == 1:
            if needle_tokens[0] in name_tokens:
                return True
            continue
        if _is_subsequence(needle_tokens, name_tokens):
            return True
        name_variants = _parse_author_variants(raw_name)
        for n_giv, n_fam in needle_variants:
            for r_giv, r_fam in name_variants:
                if n_fam == r_fam and _given_tokens_match(n_giv, r_giv):
                    return True
    return False


def doi_resolves(
    http: AcademicHttpClient,
    doi: str,
    *,
    use_cache: bool | None = None,
) -> tuple[bool | None, FetchResult]:
    """Check whether ``doi`` resolves at ``doi.org/api/handles``.

    Returns:
        - ``(True, res)`` when HTTP 200 and ``responseCode == 1`` (SUCCESS).
        - ``(False, res)`` ONLY on definite 404/410 or ``responseCode in {100, 200}`` (dead DOI).
        - ``(None, res)`` on timeout, network, 429, 5xx, or Handle server errors
          (``responseCode in {2, 3, 4, 101}`` / unknown — NEVER false CONFLICT).
    """
    norm = normalize_doi_strict(doi)
    if not norm:
        return False, FetchResult(
            status_code=400,
            payload=None,
            not_found=True,
            error_message="Empty or malformed DOI",
        )
    url = f"{DOI_HANDLES_API}/{urllib.parse.quote(norm, safe='/')}"
    res = http.get_json(url, provider="doi_org", cost_tier="lookup", use_cache=use_cache)
    if res.not_found:
        return False, res
    if res.transient_error or not res.ok or not isinstance(res.payload, dict):
        return None, res
    raw_rc = res.payload.get("responseCode")
    if raw_rc == 1:
        return True, res
    if isinstance(raw_rc, int) and raw_rc in _HANDLE_NOT_FOUND_CODES:
        return False, res
    # RFC 3652 Handle server errors (2=ERROR, 3=SERVER_TOO_BUSY, 4=PROTOCOL_ERROR, 101, etc.)
    transient_res = FetchResult(
        status_code=res.status_code,
        payload=res.payload,
        not_found=False,
        transient_error=True,
        error_message=f"doi.org handle API returned transient responseCode={raw_rc!r}",
        from_cache=res.from_cache,
        url=res.url,
        headers=res.headers,
    )
    return None, transient_res


@dataclass
class ReconciliationResult:
    """Output of Layer A multi-source bibliographic reconciliation."""

    status: VerificationStatus
    reconciliation_score: float | None = None
    agreeing_sources: list[AuthoritySource] = field(default_factory=list)
    sources_consulted: list[AuthoritySource] = field(default_factory=list)
    records: list[ProviderRecord] = field(default_factory=list)
    canonical_record: ProviderRecord | None = None
    doi_resolved: bool | None = None
    vor_status: VorStatus = "unknown"
    vor_doi: str | None = None
    peer_reviewed: bool | None = None
    has_transient_error: bool = False
    issues: list[str] = field(default_factory=list)
    warnings: list[CliMessage] = field(default_factory=list)
    rejected_candidates: list[str] = field(default_factory=list)


def _fits_constraints(rec: ProviderRecord, year: int | None, author: str | None) -> bool:
    if year is not None and rec.year is not None and abs(rec.year - year) > 1:
        return False
    if author and rec.authors and not author_matches(author, rec.author_display_names()):
        return False
    return True


def _select_best_candidate(
    records: list[ProviderRecord],
    *,
    title: str | None,
    year: int | None,
    author: str | None,
    rejected: list[str],
) -> ProviderRecord | None:
    if not records:
        return None
    if not title:
        return records[0]
    close = [r for r in records if text_similarity(r.title, title) >= TITLE_MATCH_THRESHOLD]
    fitting = [r for r in close if _fits_constraints(r, year, author)]
    for rec in close:
        if rec not in fitting:
            rejected.append(
                f"{rec.provider}: similar title rejected by year/author mismatch "
                f"({rec.year}, {rec.title})"
            )
    if not fitting:
        return None
    return max(fitting, key=lambda r: text_similarity(r.title, title))


def _resolve_preprint_vor(
    records: Sequence[ProviderRecord],
    target_doi: str | None,
    *,
    queried_doi: str | None = None,
    queried_arxiv_id: str | None = None,
    linked_vor_doi: str | None = None,
) -> tuple[VorStatus, str | None, bool | None, list[CliMessage]]:
    """Determine Preprint vs Version-of-Record (VoR) status across provider records."""
    warnings: list[CliMessage] = []
    vor_doi: str | None = clean_doi_for_schema(linked_vor_doi)
    any_preprint = False
    any_vor = False
    any_not_applicable = False
    peer_reviewed: bool | None = None
    genuine_vor_dois: list[str] = []

    q_doi = clean_doi_for_schema(queried_doi)
    t_doi = clean_doi_for_schema(target_doi)
    if vor_doi and vor_doi == q_doi and not _is_preprint_doi(q_doi):
        vor_doi = None

    for rec in records:
        rec_doi = clean_doi_for_schema(rec.doi)
        rec_arxiv_only = _is_arxiv_only_record(rec)
        rec_is_preprint = (
            rec.is_preprint
            or rec.vor_status in ("preprint_only", "superseded_by_vor")
            or rec_arxiv_only
        )
        if rec.vor_doi:
            cand_vor = clean_doi_for_schema(rec.vor_doi)
            if (
                cand_vor
                and cand_vor != t_doi
                and cand_vor != q_doi
                and not _is_preprint_doi(cand_vor)
            ):
                vor_doi = vor_doi or cand_vor
        if rec_is_preprint:
            any_preprint = True
        elif rec.vor_status == "vor" or rec.preprint_dois:
            any_vor = True
            if rec_doi and not _is_preprint_doi(rec_doi) and rec_doi not in genuine_vor_dois:
                genuine_vor_dois.append(rec_doi)
            if rec.peer_reviewed is True:
                peer_reviewed = True
        if rec.vor_status == "not_applicable":
            any_not_applicable = True

    if queried_arxiv_id and not (q_doi and not _is_preprint_doi(q_doi)):
        any_preprint = True

    # If caller queried a preprint/arXiv and a genuine published VoR DOI was also found, link it
    if vor_doi is None and any_preprint and genuine_vor_dois:
        if not (q_doi and q_doi in genuine_vor_dois):
            vor_doi = genuine_vor_dois[0]

    if vor_doi:
        warnings.append(
            CliMessage(
                code="PREPRINT_SUPERSEDED_BY_VOR",
                message=(
                    f"Preprint is superseded by published Version of Record (VoR) DOI: {vor_doi}."
                ),
                remediation=(
                    f"Verify and cite the peer-reviewed VoR ({vor_doi}) instead of the preprint."
                ),
                details={"vor_doi": vor_doi},
            )
        )
        return "superseded_by_vor", vor_doi, False, warnings

    if any_preprint and not (any_vor and q_doi and q_doi in genuine_vor_dois):
        warnings.append(
            CliMessage(
                code="PREPRINT_NOT_PEER_REVIEWED",
                message="Source appears to be a preprint without a resolved peer-reviewed VoR.",
                remediation=(
                    "Verify whether a peer-reviewed version exists; mark claims accordingly."
                ),
            )
        )
        return "preprint_only", None, False, warnings

    if any_vor:
        return "vor", None, (True if peer_reviewed is None else peer_reviewed), warnings

    if any_not_applicable:
        return "not_applicable", None, None, warnings

    return "unknown", None, peer_reviewed, warnings


def _merge_canonical(records: Sequence[ProviderRecord]) -> ProviderRecord | None:
    if not records:
        return None
    # Prefer Crossref -> OpenAlex -> Europe PMC as primary bibliographic record
    priority = {"crossref": 0, "openalex": 1, "europe_pmc": 2, "arxiv": 3}
    ordered = sorted(records, key=lambda r: priority.get(r.provider, 99))
    base = ProviderRecord(**ordered[0].__dict__)
    base.authors = list(ordered[0].authors)
    base.preprint_dois = list(ordered[0].preprint_dois)
    base.referenced_dois = list(ordered[0].referenced_dois)
    base.referenced_openalex_ids = list(ordered[0].referenced_openalex_ids)

    for extra in ordered[1:]:
        if not base.doi and extra.doi:
            base.doi = extra.doi
        if not base.openalex_id and extra.openalex_id:
            base.openalex_id = extra.openalex_id
        if not base.pmid and extra.pmid:
            base.pmid = extra.pmid
        if not base.pmcid and extra.pmcid:
            base.pmcid = extra.pmcid
        if not base.arxiv_id and extra.arxiv_id:
            base.arxiv_id = extra.arxiv_id
        if not base.isbn and extra.isbn:
            base.isbn = extra.isbn
        if not base.year and extra.year:
            base.year = extra.year
        if not base.authors and extra.authors:
            base.authors = list(extra.authors)
        if not base.venue and extra.venue:
            base.venue = extra.venue
        if (not base.abstract or len(extra.abstract or "") > len(base.abstract)) and extra.abstract:
            base.abstract = extra.abstract
        if not base.oa_pdf_url and extra.oa_pdf_url:
            base.oa_pdf_url = extra.oa_pdf_url
        if not base.content_license and extra.content_license:
            base.content_license = extra.content_license
        if extra.jats_xml_available:
            base.jats_xml_available = True
            base.jats_xml_url = base.jats_xml_url or extra.jats_xml_url
        if not base.vor_doi and extra.vor_doi:
            base.vor_doi = extra.vor_doi
    return base


def reconcile_source(
    http: AcademicHttpClient,
    *,
    doi: str | None = None,
    title: str | None = None,
    year: int | None = None,
    author: str | None = None,
    arxiv_id: str | None = None,
    openalex_id: str | None = None,
    mailto: str | None = None,
    include_europe_pmc: bool = True,
    use_cache: bool | None = None,
) -> ReconciliationResult:
    """Reconcile a query across Crossref, OpenAlex, Europe PMC, arXiv, and ``doi.org``."""
    norm_doi = normalize_doi_strict(doi)
    clean_title = (title or "").strip() or None
    clean_arxiv_id = arxiv.normalize_arxiv_id(arxiv_id) if arxiv_id else None
    clean_oa_id = clean_openalex_id(openalex_id)
    if clean_arxiv_id is None and norm_doi:
        m_arx = _ARXIV_DOI_RE.match(norm_doi)
        if m_arx:
            clean_arxiv_id = arxiv.normalize_arxiv_id(m_arx.group(1))
    if not norm_doi and not clean_title and not clean_arxiv_id and not clean_oa_id:
        raise ValueError("reconcile_source requires doi, title, arxiv_id, or openalex_id.")

    found: list[ProviderRecord] = []
    sources_consulted: list[AuthoritySource] = []
    rejected: list[str] = []
    warnings: list[CliMessage] = []
    has_transient = False
    cr_raw: dict[str, Any] | None = None
    oa_raw: dict[str, Any] | None = None

    def _note_fetch(provider: AuthoritySource, res: FetchResult) -> None:
        nonlocal has_transient
        if provider not in sources_consulted:
            sources_consulted.append(provider)
        if res.transient_error:
            has_transient = True
            warnings.append(
                CliMessage(
                    code="PROVIDER_TRANSIENT_ERROR",
                    message=(
                        f"{provider} request encountered a transient error: "
                        f"{res.error_message or res.status_code}"
                    ),
                )
            )

    # 1. Crossref (Polite Pool, Zero-Key Day-1)
    if norm_doi:
        cr_rec, cr_res = crossref.lookup_doi(http, norm_doi, mailto=mailto, use_cache=use_cache)
        _note_fetch("crossref", cr_res)
        if cr_rec is not None:
            found.append(cr_rec)
            if isinstance(cr_res.payload, dict):
                cr_raw = cr_res.payload
    elif clean_title:
        cr_list, cr_res = crossref.search_works(
            http, clean_title, limit=5, bibliographic=True, mailto=mailto, use_cache=use_cache
        )
        _note_fetch("crossref", cr_res)
        best = _select_best_candidate(
            cr_list, title=clean_title, year=year, author=author, rejected=rejected
        )
        if best is not None:
            found.append(best)

    # 2. OpenAlex ($0 singleton DOI or Work-ID lookup; search when keyed)
    if norm_doi:
        oa_rec, oa_res = openalex.lookup_doi(http, norm_doi, use_cache=use_cache)
        _note_fetch("openalex", oa_res)
        if oa_rec is not None:
            found.append(oa_rec)
            if isinstance(oa_res.payload, dict):
                oa_raw = oa_res.payload
    elif clean_oa_id:
        oa_rec, oa_res = openalex.lookup_work_id(http, clean_oa_id, use_cache=use_cache)
        _note_fetch("openalex", oa_res)
        if oa_rec is not None:
            found.append(oa_rec)
            if isinstance(oa_res.payload, dict):
                oa_raw = oa_res.payload
    elif clean_title and get_openalex_api_key() is not None:
        oa_list, oa_res = openalex.search_works(
            http, clean_title, limit=5, per_page=100, use_cache=use_cache
        )
        _note_fetch("openalex", oa_res)
        best = _select_best_candidate(
            oa_list, title=clean_title, year=year, author=author, rejected=rejected
        )
        if best is not None:
            found.append(best)

    # 3. Europe PMC (Zero-Key Day-1 fallback / enrichment when <2 matches or title search)
    if include_europe_pmc and (len(found) < 2 or not norm_doi):
        if norm_doi:
            epmc_rec, epmc_res = europe_pmc.lookup_doi(http, norm_doi, use_cache=use_cache)
            _note_fetch("europe_pmc", epmc_res)
            if epmc_rec is not None:
                found.append(epmc_rec)
        elif clean_title:
            epmc_list, epmc_res = europe_pmc.search_works(
                http, clean_title, limit=5, use_cache=use_cache
            )
            _note_fetch("europe_pmc", epmc_res)
            best = _select_best_candidate(
                epmc_list, title=clean_title, year=year, author=author, rejected=rejected
            )
            if best is not None:
                found.append(best)

    # 3b. Deterministic arXiv lookup when arxiv_id (or 10.48550/arXiv.* DOI) is present
    if clean_arxiv_id:
        arx_rec, arx_res = arxiv.lookup_arxiv_id(http, clean_arxiv_id, use_cache=use_cache)
        _note_fetch("arxiv", arx_res)
        if arx_rec is not None:
            found.append(arx_rec)

    # 4. Compare retrieved records against reference query and resolve DOI via doi.org
    issues: list[str] = []
    agreeing: list[AuthoritySource] = []
    ref_title = clean_title or (found[0].title if found else None)
    ref_year = year if year is not None else (found[0].year if found else None)
    ref_authors = [author] if author else (found[0].author_display_names() if found else [])
    similarity_scores: list[float] = []
    linked_vor_doi: str | None = None

    resolved_cache: dict[str, bool | None] = {}
    doi_transient = False

    def _check_doi_handle(candidate_doi: str) -> bool | None:
        nonlocal doi_transient, has_transient
        if candidate_doi not in resolved_cache:
            resolved, handle_res = doi_resolves(http, candidate_doi, use_cache=use_cache)
            resolved_cache[candidate_doi] = resolved
            if resolved is None:
                doi_transient = True
                has_transient = True
                warnings.append(
                    CliMessage(
                        code="DOI_ORG_TRANSIENT_ERROR",
                        message=(
                            f"doi.org handle check for {candidate_doi} failed due to transient "
                            "network/timeout error: "
                            f"{handle_res.error_message or handle_res.status_code}"
                        ),
                    )
                )
        return resolved_cache[candidate_doi]

    # Always check requested DOI directly at doi.org even if providers returned 404 or timed out
    primary_doi_resolved: bool | None = None
    if norm_doi:
        primary_doi_resolved = _check_doi_handle(norm_doi)
        if primary_doi_resolved is False:
            issues.append(f"DOI {norm_doi} does not resolve at doi.org (404 / invalid handle).")

    # Pre-collect secondary/translated titles from Crossref & OpenAlex raw payloads
    cr_alt_titles = _extract_crossref_alt_titles(cr_raw)
    oa_alt_titles = _extract_openalex_alt_titles(oa_raw)
    crossref_primary_title = next((r.title for r in found if r.provider == "crossref"), None)
    crossref_alt_matched = bool(
        ref_title
        and any(text_similarity(t, ref_title) >= TITLE_MATCH_THRESHOLD for t in cr_alt_titles)
    )

    for rec in found:
        ok = True
        year_ok = not (year is not None and rec.year is not None and abs(rec.year - year) > 1)
        if not year_ok:
            issues.append(f"{rec.provider}: year {rec.year} != {year}")
            ok = False

        author_ok = not (
            author and rec.authors and not author_matches(author, rec.author_display_names())
        )
        if not author_ok:
            issues.append(f"{rec.provider}: author {author!r} not in author list")
            ok = False

        zenodo_linked = False
        preprint_vor_linked = False
        doi_ok = True
        if norm_doi and rec.doi and rec.doi != norm_doi:
            if _are_linked_zenodo_dois(
                norm_doi,
                rec.doi,
                cr_raw,
                oa_raw,
                rec_b=rec,
                query_author=author,
                query_title=ref_title,
                query_year=year,
            ):
                zenodo_linked = True
                warnings.append(
                    CliMessage(
                        code="ZENODO_VERSION_CONCEPT_DOI",
                        message=(
                            f"{rec.provider} resolved Zenodo DOI {norm_doi} to linked "
                            f"version/concept DOI {rec.doi}."
                        ),
                        details={"queried_doi": norm_doi, "resolved_doi": rec.doi},
                    )
                )
            elif _is_linked_preprint_vor_doi(
                norm_doi,
                rec,
                found,
                crossref_raw=cr_raw,
                openalex_raw=oa_raw,
                queried_arxiv_id=clean_arxiv_id,
            ):
                preprint_vor_linked = True
                if not _is_preprint_doi(rec.doi) and not rec.is_preprint:
                    linked_vor_doi = linked_vor_doi or rec.doi
            else:
                issues.append(f"{rec.provider}: DOI {rec.doi} != {norm_doi}")
                doi_ok = False
                ok = False

        sim = text_similarity(rec.title, ref_title) if ref_title else 1.0
        if ref_title and sim < TITLE_MATCH_THRESHOLD:
            rec_alt_titles = [rec.title]
            if rec.provider == "crossref":
                rec_alt_titles.extend(t for t in cr_alt_titles if t not in rec_alt_titles)
            elif rec.provider == "openalex":
                rec_alt_titles.extend(t for t in oa_alt_titles if t not in rec_alt_titles)
            best_alt_sim = max(text_similarity(t, ref_title) for t in rec_alt_titles)

            alt_title_ok = best_alt_sim >= TITLE_MATCH_THRESHOLD or (
                crossref_alt_matched
                and crossref_primary_title is not None
                and text_similarity(rec.title, crossref_primary_title) >= TITLE_MATCH_THRESHOLD
            )
            bilingual_year_ok = (
                ref_year is not None and rec.year is not None and abs(ref_year - rec.year) <= 1
            )
            bilingual_author_ok = bool(rec.authors) and (
                author_ok
                if author
                else _authors_overlap(ref_authors, rec.author_display_names())
            )
            bilingual_doi_ok = (
                norm_doi is not None
                and primary_doi_resolved is True
                and doi_ok
                and year_ok
                and author_ok
                and bilingual_year_ok
                and bilingual_author_ok
                and _looks_cross_language_pair(ref_title, rec.title, rec.language)
            )
            if alt_title_ok or bilingual_doi_ok:
                effective_sim = max(sim, best_alt_sim, TITLE_MATCH_THRESHOLD)
                similarity_scores.append(effective_sim)
                warnings.append(
                    CliMessage(
                        code="BILINGUAL_TITLE_VARIANT",
                        message=(
                            f"{rec.provider}: bilingual/alternate title variant accepted on "
                            f"verified DOI/metadata (primary similarity={sim:.2f})."
                        ),
                        details={
                            "provider": rec.provider,
                            "title_similarity": round(sim, 4),
                            "query_title": ref_title,
                            "provider_title": rec.title,
                            "matched_via": "alternate_title" if alt_title_ok else "doi_bilingual",
                        },
                    )
                )
            else:
                similarity_scores.append(sim)
                issues.append(
                    f"{rec.provider}: title mismatch "
                    f"(similarity={sim:.2f} < {TITLE_MATCH_THRESHOLD:.2f})"
                )
                ok = False
        else:
            similarity_scores.append(sim)

        rec_doi = clean_doi_for_schema(rec.doi)
        if rec_doi and not (
            (zenodo_linked or preprint_vor_linked) and primary_doi_resolved is True
        ):
            resolved = _check_doi_handle(rec_doi)
            if primary_doi_resolved is None:
                primary_doi_resolved = resolved
            if resolved is False:
                msg = f"{rec.provider}: DOI {rec_doi} does not resolve at doi.org."
                primary_404 = f"DOI {rec_doi} does not resolve at doi.org (404 / invalid handle)."
                if msg not in issues and primary_404 not in issues:
                    issues.append(msg)
                ok = False

        if ok and rec.provider not in agreeing:
            agreeing.append(rec.provider)

    # 4b. Cross-check retrieved records across providers (blocks distinct-paper merges)
    if len(found) >= 2:
        cross_conflicts = _check_cross_provider_consistency(
            found,
            crossref_raw=cr_raw,
            openalex_raw=oa_raw,
        )
        for msg in cross_conflicts:
            if msg not in issues:
                issues.append(msg)

    # 5. Preprint -> VoR detection
    canonical = _merge_canonical(found)
    target_doi_final = norm_doi or (canonical.doi if canonical else None)
    vor_status, vor_doi, peer_reviewed, vor_warnings = _resolve_preprint_vor(
        found,
        target_doi_final,
        queried_doi=norm_doi,
        queried_arxiv_id=clean_arxiv_id,
        linked_vor_doi=linked_vor_doi,
    )
    warnings.extend(vor_warnings)

    # 6. Final Layer A reconciliation status (strictly separating TRANSIENT_ERROR from CONFLICT!)
    if not found:
        if doi_transient or has_transient:
            status = VerificationStatus.TRANSIENT_ERROR
        else:
            status = VerificationStatus.NOT_FOUND
    elif issues:
        status = VerificationStatus.CONFLICT
    elif doi_transient:
        status = VerificationStatus.TRANSIENT_ERROR
    elif len(agreeing) >= 2:
        status = VerificationStatus.VERIFIED
    elif len(agreeing) == 1:
        status = VerificationStatus.PARTIAL
    else:
        status = VerificationStatus.UNVERIFIED

    score: float | None = None
    if similarity_scores:
        avg_sim = sum(similarity_scores) / len(similarity_scores)
        if status == VerificationStatus.VERIFIED:
            score = round(min(1.0, avg_sim), 4)
        elif status == VerificationStatus.PARTIAL:
            score = round(min(0.89, avg_sim * 0.85), 4)
        elif status == VerificationStatus.CONFLICT:
            score = round(min(0.49, avg_sim * 0.4), 4)
        else:
            score = round(avg_sim * 0.5, 4)

    return ReconciliationResult(
        status=status,
        reconciliation_score=score,
        agreeing_sources=agreeing,
        sources_consulted=sources_consulted,
        records=found,
        canonical_record=canonical,
        doi_resolved=primary_doi_resolved,
        vor_status=vor_status,
        vor_doi=vor_doi,
        peer_reviewed=peer_reviewed,
        has_transient_error=has_transient,
        issues=issues,
        warnings=warnings,
        rejected_candidates=rejected,
    )
