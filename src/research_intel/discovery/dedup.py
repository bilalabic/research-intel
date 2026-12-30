"""Clean-room MIT ASySD-grade multi-source deduplication engine (R23-061, R23-021).

Implements deterministic, zero-LLM, O(N log N) bibliographic deduplication inspired by
ASySD (Hair et al., 2023) and SRA-Deduplicator (Clark et al., 2020):

- 6-key O(N log N) deterministic blocking:
  1. Normalized DOI (incl. ``10.48550/arxiv.<base>`` bridge & linked VoR/preprint DOIs)
  2. Persistent IDs (PMID, PMCID, ISBN, YÖK thesis no, TR Dizin ID, DergiPark OAI ID,
     OpenAlex ID, Semantic Scholar paper ID)
  3. Version-stripped arXiv base ID & linked VoR bridges
  4. ``(year_bucket, folded_first_author_surname[:4], top3_rare_title_token)``
  5. ``(year_bucket, volume, start_page)`` — catches bilingual TR<->EN dual titles
  6. Deterministic 3-gram MinHash LSH signature bands (pure stdlib ``zlib.crc32``)
- Hard vetoes (never auto-merge):
  - Distinct valid DOIs (unless linked preprint<->VoR)
  - Distinct valid PMIDs or YÖK thesis numbers
  - Editorial / notice asymmetry (e.g. ``Comment on ...``, ``Erratum``, ``Corrigendum``,
    ``Retraction`` vs original article) and distinct series parts (``Part I`` vs ``Part II``)
  - Generic editorial titles without matching author + volume + start page
  - Distinct non-empty ``(volume, start_page)`` in the same journal & year
- 3-zone policy (``auto_merge`` / ``gray_zone`` / ``distinct``)
- Diameter-guarded Union-Find clustering (prevents transitive chain collapse and
  transitive DOI collisions)
- Monotonic richness survivorship (never downgrades ``RETRACTED_BLOCKED`` or
  ``L1_FULLTEXT_SPAN`` records; preserves existing ``source_id`` and ``citekey``)
- Audited ``sources/dedup_log.jsonl`` ledger (locked append) + SHA-256 tamper-sealed
  gray-zone review packets under ``.research/dedup/``.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import secrets
import unicodedata
import zlib
from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

from research_intel.core.io_utils import workspace_file_lock, write_text_utf8
from research_intel.core.security import redact_secrets
from research_intel.core.text import fold_tr, norm_words, normalize_doi
from research_intel.core.workspace import Workspace
from research_intel.discovery.http_client import (
    ProviderRecord,
    clean_doi_for_schema,
    clean_openalex_id,
    clean_pmcid,
    clean_pmid,
)
from research_intel.schemas.catalog import (
    CslAuthor,
    LifecycleStatus,
    RetractionStatus,
    SourceRecord,
    VorStatus,
)
from research_intel.schemas.common import (
    SCHEMA_VERSION,
    EvidenceTier,
    VerificationStatus,
    utc_now_iso,
)

DedupDecision = Literal["auto_merge", "gray_zone", "distinct"]

DEFAULT_AUTO_MERGE_THRESHOLD: float = 0.92
DEFAULT_GRAY_ZONE_THRESHOLD: float = 0.75
DEFAULT_DIAMETER_THRESHOLD: float = 0.70

_MAX_NON_ID_BUCKET_EXHAUSTIVE: int = 24
_MAX_ID_BUCKET_EXHAUSTIVE: int = 16
_EXACT_DIAMETER_PAIR_CAP: int = 64
_MERSENNE_PRIME: int = (1 << 31) - 1

# Deterministic MinHash universal-hash coefficients (16 hashes -> 4 bands x 4 rows)
_MINHASH_COEFFS: tuple[tuple[int, int], ...] = (
    (1103515245, 12345),
    (1664525, 1013904223),
    (214013, 2531011),
    (48271, 65537),
    (69621, 131071),
    (16807, 524287),
    (2654435761 % _MERSENNE_PRIME, 97531),
    (2246822519 % _MERSENNE_PRIME, 314159),
    (3266489917 % _MERSENNE_PRIME, 271828),
    (668265263, 1618033),
    (374761393, 1414213),
    (1597334677, 1732050),
    (747796405, 2236067),
    (2891336453 % _MERSENNE_PRIME, 2449489),
    (1280265347, 2645751),
    (196314165, 2828427),
)

_STOP_TOKENS: frozenset[str] = frozenset(
    {
        # English function / ultra-frequent academic stop tokens
        "the",
        "and",
        "for",
        "with",
        "from",
        "that",
        "this",
        "into",
        "over",
        "under",
        "between",
        "among",
        "using",
        "based",
        "study",
        "analysis",
        "review",
        "effect",
        "effects",
        "model",
        "models",
        "data",
        "system",
        "systems",
        "approach",
        "method",
        "methods",
        "case",
        "new",
        "evaluation",
        "application",
        "results",
        "research",
        "paper",
        "article",
        "toward",
        "towards",
        # Turkish function / ultra-frequent academic stop tokens (ASCII-folded)
        "bir",
        "ile",
        "icin",
        "olan",
        "olarak",
        "uzerine",
        "uzerinde",
        "iliskin",
        "gore",
        "dair",
        "veya",
        "yada",
        "arastirma",
        "calisma",
        "inceleme",
        "analizi",
        "etkisi",
        "modeli",
        "yontemi",
        "sistemi",
        "yaklasimi",
        "degerlendirilmesi",
    }
)

_TR_DIACRITICS: frozenset[str] = frozenset("çğıöşüÇĞİÖŞÜ")

_ARXIV_BASE_RE = re.compile(
    r"(?:^|/|arxiv:|10\.48550/arxiv\.)"
    r"([0-9]{4}\.[0-9]{4,5}|[a-z-]+/[0-9]{7})(?:v[0-9]+)?$",
    re.IGNORECASE,
)
_ARXIV_VERSION_RE = re.compile(r"v([0-9]+)$", re.IGNORECASE)
_START_PAGE_RE = re.compile(r"^\s*([a-z]?[0-9]+)", re.IGNORECASE)

_GENERIC_EDITORIAL_TITLES: frozenset[str] = frozenset(
    {
        "editorial",
        "preface",
        "foreword",
        "introduction",
        "comment",
        "comments",
        "commentary",
        "corrigendum",
        "erratum",
        "retraction",
        "retraction note",
        "retraction notice",
        "expression of concern",
        "author correction",
        "publisher correction",
        "correction",
        "addendum",
        "reply",
        "response",
        "rejoinder",
        "letter",
        "letter to the editor",
        "letters to the editor",
        "book review",
        "book reviews",
        "in memoriam",
        "obituary",
        "news",
        "announcement",
        "editoryal",
        "editorden",
        "on soz",
        "onsoz",
        "duzeltme",
        "geri cekme",
        "kitap incelemesi",
        "kitap tanitimi",
    }
)

_EDITORIAL_NOTICE_PREFIXES: tuple[str, ...] = (
    "comment on ",
    "comments on ",
    "commentary on ",
    "reply to ",
    "response to ",
    "rejoinder to ",
    "erratum to ",
    "erratum for ",
    "erratum ",
    "corrigendum to ",
    "corrigendum for ",
    "corrigendum ",
    "retraction of ",
    "retraction note to ",
    "retraction note ",
    "retraction notice to ",
    "retraction notice ",
    "retracted article ",
    "retracted ",
    "expression of concern ",
    "author correction ",
    "publisher correction ",
    "correction to ",
    "correction ",
    "addendum to ",
    "addendum ",
    "editorial ",
    "book review ",
    "letter to the editor ",
    "letter regarding ",
    "duzeltme ",
    "geri cekme ",
    "editoryal ",
    "kitap incelemesi ",
)

_PART_MARKER_RE = re.compile(
    r"\b(?:part|bolum|study|paper|section|phase)\s+(i{1,3}|iv|v|vi{0,3}|[1-9][0-9]?)\b",
    re.IGNORECASE,
)

_ROMAN_TO_INT: dict[str, str] = {
    "i": "1",
    "ii": "2",
    "iii": "3",
    "iv": "4",
    "v": "5",
    "vi": "6",
    "vii": "7",
    "viii": "8",
}

PROVIDER_AUTHORITY_RANK: dict[str, int] = {
    "crossref": 10,
    "pubmed": 9,
    "europe_pmc": 8,
    "openalex": 7,
    "semantic_scholar": 6,
    "tr_dizin": 5,
    "dergipark_oai": 4,
    "harman_oai": 3,
    "datacite": 3,
    "unpaywall": 3,
    "core": 2,
    "orcid": 2,
    "arxiv": 2,
    "retraction_watch_offline": 1,
    "manual_hitl": 1,
}

EVIDENCE_TIER_RANK: dict[EvidenceTier, int] = {
    EvidenceTier.L1_FULLTEXT_SPAN: 4,
    EvidenceTier.L2_ABSTRACT_ONLY: 3,
    EvidenceTier.L3_METADATA_CITED: 2,
    EvidenceTier.UNVERIFIED_BLOCKED: 1,
    EvidenceTier.RETRACTED_BLOCKED: 0,
}

RETRACTION_RANK: dict[RetractionStatus, int] = {
    "retracted": 4,
    "expression_of_concern": 3,
    "corrected_notice": 2,
    "clean": 1,
    "unchecked": 0,
}

VOR_RANK: dict[VorStatus, int] = {
    "vor": 4,
    "superseded_by_vor": 3,
    "preprint_only": 2,
    "not_applicable": 1,
    "unknown": 0,
}

VERIFICATION_RANK: dict[VerificationStatus, int] = {
    VerificationStatus.VERIFIED: 5,
    VerificationStatus.PARTIAL: 4,
    VerificationStatus.MANUAL_HITL_VERIFIED: 3,
    VerificationStatus.UNVERIFIED: 2,
    VerificationStatus.CONFLICT: 1,
    VerificationStatus.NOT_FOUND: 1,
    VerificationStatus.RETRACTED_BLOCKED: 0,
}

LIFECYCLE_RANK: dict[LifecycleStatus, int] = {
    "cited": 7,
    "synthesized": 6,
    "full_text_parsed": 5,
    "verified": 4,
    "screened_in": 3,
    "screened_out": 2,
    "candidate": 1,
    "blocked_unverified": 0,
    "blocked_retracted": 0,
}


# ---------------------------------------------------------------------------
# Public Data Structures
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PairEvaluation:
    """Result of pairwise ASySD deduplication scoring and hard-veto evaluation."""

    decision: DedupDecision
    score: float
    match_rule: str
    veto_reason: str | None = None
    is_exact_id: bool = False
    components: dict[str, float] = field(default_factory=dict)


@dataclass(frozen=True)
class DedupCluster:
    """A single merged cluster produced by diameter-guarded Union-Find."""

    cluster_id: str
    canonical_index: int
    member_indices: tuple[int, ...]
    match_rule: str
    min_score: float
    max_score: float


@dataclass(frozen=True)
class GrayZonePair:
    """An uncertain duplicate pair requiring human or deep-tier review."""

    left_index: int
    right_index: int
    left_label: str
    right_label: str
    left_title: str
    right_title: str
    score: float
    match_rule: str
    components: dict[str, float] = field(default_factory=dict)


@dataclass
class DedupRunResult:
    """Aggregate result of running ASySD deduplication over a sequence of records."""

    clusters: list[DedupCluster] = field(default_factory=list)
    gray_zone_pairs: list[GrayZonePair] = field(default_factory=list)
    vetoed_count: int = 0
    candidate_pairs_evaluated: int = 0
    duplicates_merged: int = 0


@dataclass(frozen=True)
class _DedupProfile:
    """Normalized internal profile extracted uniformly from ProviderRecord or SourceRecord."""

    index: int
    label: str
    doi: str | None
    linked_dois: frozenset[str]
    arxiv_base: str | None
    pmid: str | None
    pmcid: str | None
    isbn: str | None
    yok_thesis_no: str | None
    trdizin_id: str | None
    dergipark_oai_id: str | None
    openalex_id: str | None
    s2_paper_id: str | None
    title_raw: str
    title_norm: str
    title_tokens: tuple[str, ...]
    content_tokens: tuple[str, ...]
    author_surnames: tuple[str, ...]
    first_author_surname: str
    year: int | None
    volume: str | None
    start_page: str | None
    venue_norm: str
    abstract_tokens: frozenset[str]
    language: str | None
    has_tr_diacritics: bool
    is_preprint: bool
    is_editorial_or_notice: bool
    is_generic_editorial: bool
    part_marker: str | None
    minhash_bands: tuple[tuple[int, ...], ...]
    title_token_set: frozenset[str] = field(default_factory=frozenset)
    author_surname_set: frozenset[str] = field(default_factory=frozenset)
    venue_token_set: frozenset[str] = field(default_factory=frozenset)
    title_compact: str = ""


# ---------------------------------------------------------------------------
# Normalization & Similarity Primitives
# ---------------------------------------------------------------------------


def normalize_arxiv_base(raw: str | None) -> str | None:
    """Extract version-stripped lowercase arXiv base ID (``2409.13740v2 -> 2409.13740``)."""
    if not raw:
        return None
    cleaned = raw.strip().rstrip("/")
    if not cleaned:
        return None
    m = _ARXIV_BASE_RE.search(cleaned)
    if m:
        return m.group(1).lower()
    return None


def _arxiv_version_num(raw: str | None) -> int:
    if not raw:
        return 0
    m = _ARXIV_VERSION_RE.search(raw.strip())
    return int(m.group(1)) if m else 0


def normalize_isbn(raw: str | None) -> str | None:
    """Normalize ISBN-10/ISBN-13 digits (lowercase X), returning None if invalid length."""
    if not raw:
        return None
    digits = re.sub(r"[^0-9xX]", "", str(raw)).lower()
    if len(digits) in (10, 13):
        return digits
    return None


def normalize_volume(raw: str | int | None) -> str | None:
    """Normalize journal volume token (strips leading zeros and punctuation)."""
    if raw is None:
        return None
    cleaned = re.sub(r"[^a-z0-9]+", "", fold_tr(str(raw), ascii_fold=True))
    if not cleaned:
        return None
    if cleaned.isdigit():
        cleaned = cleaned.lstrip("0") or "0"
    return cleaned


def extract_start_page(raw: str | None) -> str | None:
    """Extract the canonical start page token from a page range (``123-145 -> 123``)."""
    if not raw:
        return None
    m = _START_PAGE_RE.match(str(raw).strip())
    if not m:
        return None
    tok = m.group(1).lower()
    if tok.isdigit():
        tok = tok.lstrip("0") or "0"
    return tok


def extract_author_surnames(authors: Sequence[CslAuthor] | None) -> tuple[str, ...]:
    """Extract deterministic ASCII-folded author surname tokens."""
    if not authors:
        return ()
    surnames: list[str] = []
    for author in authors:
        raw = author.family or author.literal or author.given or ""
        norm = norm_words(raw)
        if not norm:
            continue
        parts = norm.split()
        # Use final surname token (handles "van der Waals" -> "waals" and "Ayse Yilmaz" -> "yilmaz")
        surname = parts[-1]
        if surname and surname not in surnames:
            surnames.append(surname)
    return tuple(surnames)


def _detect_editorial_flags(title_norm: str, title_tokens: tuple[str, ...]) -> tuple[bool, bool]:
    """Return ``(is_editorial_or_notice, is_generic_editorial)``."""
    if not title_norm:
        return False, False
    if title_norm in _GENERIC_EDITORIAL_TITLES:
        return True, True
    for prefix in _EDITORIAL_NOTICE_PREFIXES:
        if title_norm.startswith(prefix):
            is_generic = len(title_tokens) <= 4 or prefix in {
                "editorial ",
                "corrigendum ",
                "erratum ",
                "comment on ",
                "comments on ",
                "retraction ",
                "retraction notice ",
                "retraction note ",
                "book review ",
                "letter to the editor ",
            }
            return True, is_generic
    return False, False


def _extract_part_marker(title_norm: str) -> str | None:
    m = _PART_MARKER_RE.search(title_norm)
    if not m:
        return None
    raw = m.group(1).lower()
    return _ROMAN_TO_INT.get(raw, raw)


def compute_minhash_bands(
    text: str,
    *,
    num_bands: int = 4,
    rows_per_band: int = 4,
) -> tuple[tuple[int, ...], ...]:
    """Compute deterministic character 3-gram MinHash LSH bands via ``zlib.crc32``."""
    if len(text) < 6:
        return ()
    total_hashes = num_bands * rows_per_band
    if total_hashes > len(_MINHASH_COEFFS):
        raise ValueError("Requested MinHash size exceeds precomputed deterministic coefficients.")

    shingles = {
        zlib.crc32(text[i : i + 3].encode("utf-8")) & 0xFFFFFFFF
        for i in range(len(text) - 2)
    }
    if not shingles:
        return ()

    sig: list[int] = []
    p = _MERSENNE_PRIME
    for idx in range(total_hashes):
        a, b = _MINHASH_COEFFS[idx]
        min_val = min((a * h + b) % p for h in shingles)
        sig.append(min_val)

    return tuple(
        tuple(sig[band * rows_per_band : (band + 1) * rows_per_band])
        for band in range(num_bands)
    )


@lru_cache(maxsize=32768)
def _jaro_winkler_cached(s1: str, s2: str, prefix_weight: float) -> float:
    len1, len2 = len(s1), len(s2)
    match_distance = max(len1, len2) // 2 - 1
    if match_distance < 0:
        match_distance = 0

    s1_matches = [False] * len1
    s2_matches = [False] * len2
    matches = 0
    next_pos: dict[str, int] = {}

    for i, ch1 in enumerate(s1):
        start = i - match_distance
        if start < 0:
            start = 0
        min_start = next_pos.get(ch1, 0)
        if min_start > start:
            start = min_start
        end = i + match_distance + 1
        if end > len2:
            end = len2
        if start >= end:
            continue
        pos = s2.find(ch1, start, end)
        if pos != -1:
            s1_matches[i] = True
            s2_matches[pos] = True
            next_pos[ch1] = pos + 1
            matches += 1
        else:
            next_pos[ch1] = end

    if matches == 0:
        return 0.0

    transpositions = 0
    k = 0
    for i in range(len1):
        if not s1_matches[i]:
            continue
        while not s2_matches[k]:
            k += 1
        if s1[i] != s2[k]:
            transpositions += 1
        k += 1

    jaro = (
        (matches / len1)
        + (matches / len2)
        + ((matches - transpositions / 2.0) / matches)
    ) / 3.0

    prefix_len = 0
    for ch1, ch2 in zip(s1[:4], s2[:4], strict=False):
        if ch1 == ch2:
            prefix_len += 1
        else:
            break
    return min(1.0, jaro + prefix_len * prefix_weight * (1.0 - jaro))


def jaro_winkler(s1: str, s2: str, *, prefix_weight: float = 0.1) -> float:
    """Compute exact pure-Python Jaro-Winkler similarity in ``[0.0, 1.0]``."""
    if s1 == s2:
        return 1.0 if s1 else 0.0
    if not s1 or not s2:
        return 0.0
    if s1 > s2:
        s1, s2 = s2, s1
    return _jaro_winkler_cached(s1, s2, prefix_weight)


def _token_jaccard(a: Sequence[str] | frozenset[str], b: Sequence[str] | frozenset[str]) -> float:
    sa = a if isinstance(a, frozenset) else frozenset(a)
    sb = b if isinstance(b, frozenset) else frozenset(b)
    if not sa or not sb:
        return 0.0
    inter = len(sa & sb)
    if inter == 0:
        return 0.0
    return inter / (len(sa) + len(sb) - inter)


def _title_similarity(a: _DedupProfile, b: _DedupProfile) -> float:
    if not a.title_norm or not b.title_norm:
        return 0.0
    if a.title_norm == b.title_norm:
        return 1.0
    a_compact = a.title_compact or a.title_norm.replace(" ", "")
    b_compact = b.title_compact or b.title_norm.replace(" ", "")
    if a_compact == b_compact and len(a_compact) >= 12:
        # Pure hyphenation/compound spacing difference (e.g., "meta-analytic" vs "metaanalytic")
        return 0.99
    jw = jaro_winkler(a.title_norm, b.title_norm)
    jac = _token_jaccard(
        a.title_token_set or a.title_tokens,
        b.title_token_set or b.title_tokens,
    )
    score = 0.5 * jw + 0.5 * jac
    # Subtitle-truncation boost only when shorter title is substantive (>=24 chars & >=65% ratio)
    short, long_ = (
        (a.title_norm, b.title_norm)
        if len(a.title_norm) <= len(b.title_norm)
        else (b.title_norm, a.title_norm)
    )
    if (
        len(short) >= 24
        and len(short) / len(long_) >= 0.65
        and long_.startswith(short + " ")
    ):
        score = max(score, 0.90)
    return score


def _author_similarity(a: _DedupProfile, b: _DedupProfile) -> float | None:
    if not a.author_surnames or not b.author_surnames:
        return None
    jac = _token_jaccard(
        a.author_surname_set or a.author_surnames,
        b.author_surname_set or b.author_surnames,
    )
    first_match = (
        1.0
        if (a.first_author_surname and a.first_author_surname == b.first_author_surname)
        else 0.0
    )
    sim = 0.6 * jac + 0.4 * first_match
    # Crossref references frequently list only first author ("Scott") vs full author list
    if first_match == 1.0 and min(len(a.author_surnames), len(b.author_surnames)) == 1:
        sim = max(sim, 0.85)
    return sim


def _year_similarity(a: _DedupProfile, b: _DedupProfile) -> tuple[float | None, int | None]:
    if a.year is None or b.year is None:
        return None, None
    diff = abs(a.year - b.year)
    if diff == 0:
        return 1.0, 0
    if diff == 1:
        return 0.6, 1
    if diff <= 3 and (a.is_preprint != b.is_preprint):
        return 0.4, diff
    return 0.0, diff


def _venue_similarity(a: _DedupProfile, b: _DedupProfile) -> float | None:
    if not a.venue_norm or not b.venue_norm:
        return None
    if a.venue_norm == b.venue_norm:
        return 1.0
    jw = jaro_winkler(a.venue_norm, b.venue_norm)
    jac = _token_jaccard(
        a.venue_token_set or a.venue_norm.split(),
        b.venue_token_set or b.venue_norm.split(),
    )
    return 0.5 * jw + 0.5 * jac


def _page_abstract_similarity(a: _DedupProfile, b: _DedupProfile) -> float | None:
    scores: list[float] = []
    if a.start_page and b.start_page:
        scores.append(1.0 if a.start_page == b.start_page else 0.0)
    if len(a.abstract_tokens) >= 8 and len(b.abstract_tokens) >= 8:
        scores.append(_token_jaccard(a.abstract_tokens, b.abstract_tokens))
    if not scores:
        return None
    return sum(scores) / len(scores)


# ---------------------------------------------------------------------------
# Profile Extraction (ProviderRecord & SourceRecord)
# ---------------------------------------------------------------------------


def _build_profile(record: ProviderRecord | SourceRecord, index: int) -> _DedupProfile:
    if isinstance(record, ProviderRecord):
        doi = clean_doi_for_schema(record.doi) or normalize_doi(record.doi)
        vor_doi = clean_doi_for_schema(record.vor_doi) or normalize_doi(record.vor_doi)
        linked = set()
        if doi:
            linked.add(doi)
        if vor_doi:
            linked.add(vor_doi)
        for pd in record.preprint_dois:
            nd = clean_doi_for_schema(pd) or normalize_doi(pd)
            if nd:
                linked.add(nd)
        arxiv_base = normalize_arxiv_base(record.arxiv_id) or normalize_arxiv_base(doi)
        pmid = clean_pmid(record.pmid)
        pmcid = clean_pmcid(record.pmcid)
        isbn = normalize_isbn(record.isbn)
        yok_thesis_no = None
        trdizin_id = None
        dergipark_oai_id = None
        openalex_id = clean_openalex_id(record.openalex_id)
        s2_paper_id = None
        title_raw = (record.title or "").strip()
        authors = record.authors
        year = record.year
        volume = normalize_volume(record.volume)
        start_page = extract_start_page(record.page)
        venue_raw = record.venue or ""
        abstract_raw = record.abstract or ""
        language = (record.language or "").strip().lower() or None
        is_preprint = bool(
            record.is_preprint
            or record.vor_status in ("preprint_only", "superseded_by_vor")
        )
        label = f"{record.provider}:{doi or arxiv_base or openalex_id or index}"
    else:
        doi = clean_doi_for_schema(record.identifiers.doi or record.csl.DOI) or normalize_doi(
            record.identifiers.doi or record.csl.DOI
        )
        vor_doi = clean_doi_for_schema(record.verification.superseded_by_doi) or normalize_doi(
            record.verification.superseded_by_doi
        )
        linked = set()
        if doi:
            linked.add(doi)
        if vor_doi:
            linked.add(vor_doi)
        arxiv_base = normalize_arxiv_base(record.identifiers.arxiv_id) or normalize_arxiv_base(doi)
        pmid = clean_pmid(record.identifiers.pmid)
        pmcid = clean_pmcid(record.identifiers.pmcid)
        isbn = normalize_isbn(record.identifiers.isbn or record.csl.ISBN)
        yok_thesis_no = record.identifiers.yok_thesis_no
        trdizin_id = (record.identifiers.trdizin_id or "").strip().lower() or None
        dergipark_oai_id = (record.identifiers.dergipark_oai_id or "").strip().lower() or None
        openalex_id = clean_openalex_id(record.identifiers.openalex_id)
        s2_paper_id = (record.identifiers.s2_paper_id or "").strip().lower() or None
        title_raw = (record.csl.title or "").strip()
        authors = record.csl.author or []
        year = None
        if record.csl.issued and record.csl.issued.date_parts and record.csl.issued.date_parts[0]:
            raw_y = record.csl.issued.date_parts[0][0]
            if isinstance(raw_y, int):
                year = raw_y
        volume = normalize_volume(record.csl.volume)
        start_page = extract_start_page(record.csl.page)
        venue_raw = record.csl.container_title or ""
        abstract_raw = record.csl.abstract or ""
        language = (record.csl.language or "").strip().lower() or None
        is_preprint = bool(
            record.verification.vor_status in ("preprint_only", "superseded_by_vor")
            or "preprint" in record.tags
            or (arxiv_base is not None and doi is None)
        )
        label = record.source_id

    nfc_title = unicodedata.normalize("NFC", title_raw)
    has_tr = any(ch in _TR_DIACRITICS for ch in nfc_title)
    title_norm = norm_words(title_raw)
    title_tokens = tuple(title_norm.split())
    content = tuple(t for t in title_tokens if len(t) >= 3 and t not in _STOP_TOKENS)
    if not content:
        content = tuple(t for t in title_tokens if len(t) >= 2)
    surnames = extract_author_surnames(authors)
    first_surname = surnames[0] if surnames else ""
    venue_norm = norm_words(venue_raw)
    abs_words = norm_words(abstract_raw[:1500]).split()
    abs_tokens = frozenset(w for w in abs_words if len(w) >= 4 and w not in _STOP_TOKENS)
    is_editorial, is_generic = _detect_editorial_flags(title_norm, title_tokens)
    part_marker = _extract_part_marker(title_norm)
    minhash = compute_minhash_bands(title_norm)

    return _DedupProfile(
        index=index,
        label=label,
        doi=doi,
        linked_dois=frozenset(linked),
        arxiv_base=arxiv_base,
        pmid=pmid,
        pmcid=pmcid,
        isbn=isbn,
        yok_thesis_no=yok_thesis_no,
        trdizin_id=trdizin_id,
        dergipark_oai_id=dergipark_oai_id,
        openalex_id=openalex_id,
        s2_paper_id=s2_paper_id,
        title_raw=title_raw,
        title_norm=title_norm,
        title_tokens=title_tokens,
        content_tokens=content,
        author_surnames=surnames,
        first_author_surname=first_surname,
        year=year,
        volume=volume,
        start_page=start_page,
        venue_norm=venue_norm,
        abstract_tokens=abs_tokens,
        language=language,
        has_tr_diacritics=has_tr,
        is_preprint=is_preprint,
        is_editorial_or_notice=is_editorial,
        is_generic_editorial=is_generic,
        part_marker=part_marker,
        minhash_bands=minhash,
        title_token_set=frozenset(title_tokens),
        author_surname_set=frozenset(surnames),
        venue_token_set=frozenset(venue_norm.split()) if venue_norm else frozenset(),
        title_compact=title_norm.replace(" ", ""),
    )


# ---------------------------------------------------------------------------
# Pairwise Hard Vetoes, Composite Scorer & 3-Zone Policy
# ---------------------------------------------------------------------------


def _are_linked_preprint_vor(a: _DedupProfile, b: _DedupProfile) -> bool:
    if a.arxiv_base and b.arxiv_base and a.arxiv_base == b.arxiv_base:
        return True
    if a.doi and a.doi in b.linked_dois:
        return True
    if b.doi and b.doi in a.linked_dois:
        return True
    if a.linked_dois and b.linked_dois and bool(a.linked_dois & b.linked_dois):
        return True
    return False


def _check_hard_vetoes(
    a: _DedupProfile,
    b: _DedupProfile,
    *,
    has_exact_id: bool,
) -> str | None:
    """Return a non-empty veto code if ``(a, b)`` MUST NEVER be merged."""
    # Veto 1: Distinct valid DOIs (unless linked preprint<->VoR)
    if a.doi and b.doi and a.doi != b.doi and not _are_linked_preprint_vor(a, b):
        return "distinct_valid_dois"

    # Veto 2: Distinct valid PMIDs
    if a.pmid and b.pmid and a.pmid != b.pmid:
        return "distinct_valid_pmids"

    # Veto 3: Distinct YÖK thesis numbers
    if a.yok_thesis_no and b.yok_thesis_no and a.yok_thesis_no != b.yok_thesis_no:
        return "distinct_yok_thesis_nos"

    # Veto 4: Editorial / notice asymmetry (never merge Comment/Erratum/Retraction with paper)
    if a.is_editorial_or_notice != b.is_editorial_or_notice and not has_exact_id:
        return "editorial_notice_asymmetry"

    # Veto 5: Distinct explicit series parts (Part I vs Part II, Study 1 vs Study 2)
    if a.part_marker and b.part_marker and a.part_marker != b.part_marker and not has_exact_id:
        return "distinct_series_parts"

    # Veto 6: Generic editorial titles without matching author + volume + start_page
    if (a.is_generic_editorial or b.is_generic_editorial) and not has_exact_id:
        author_ok = bool(
            a.first_author_surname
            and b.first_author_surname
            and a.first_author_surname == b.first_author_surname
        )
        vol_ok = bool(a.volume and b.volume and a.volume == b.volume)
        page_ok = bool(a.start_page and b.start_page and a.start_page == b.start_page)
        year_ok = a.year is None or b.year is None or a.year == b.year
        if not (author_ok and vol_ok and page_ok and year_ok):
            return "generic_editorial_without_biblio_match"

    # Veto 7: Distinct non-empty (volume, start_page) in the same journal & year
    if (
        not has_exact_id
        and a.volume
        and b.volume
        and a.start_page
        and b.start_page
        and (a.volume, a.start_page) != (b.volume, b.start_page)
    ):
        same_year = a.year is not None and b.year is not None and a.year == b.year
        vsim = _venue_similarity(a, b)
        same_or_unknown_venue = vsim is None or vsim >= 0.75
        if same_year and same_or_unknown_venue:
            return "distinct_volume_page"

    return None


def _exact_id_match_rule(a: _DedupProfile, b: _DedupProfile) -> tuple[str | None, float]:
    """Check exact persistent-ID matches (after hard-veto eligibility check)."""
    if a.doi and b.doi and a.doi == b.doi:
        return "exact_doi", 1.0
    if _are_linked_preprint_vor(a, b):
        if a.arxiv_base and b.arxiv_base and a.arxiv_base == b.arxiv_base:
            return "exact_arxiv_base", 0.99
        return "linked_preprint_vor", 0.99
    if a.pmid and b.pmid and a.pmid == b.pmid:
        return "exact_pmid", 1.0
    if a.pmcid and b.pmcid and a.pmcid == b.pmcid:
        return "exact_pmcid", 0.99
    if a.yok_thesis_no and b.yok_thesis_no and a.yok_thesis_no == b.yok_thesis_no:
        return "exact_yok_thesis_no", 1.0
    if a.trdizin_id and b.trdizin_id and a.trdizin_id == b.trdizin_id:
        return "exact_trdizin_id", 0.99
    if a.dergipark_oai_id and b.dergipark_oai_id and a.dergipark_oai_id == b.dergipark_oai_id:
        return "exact_dergipark_oai_id", 0.99
    if a.openalex_id and b.openalex_id and a.openalex_id == b.openalex_id:
        return "exact_openalex_id", 0.98
    if a.s2_paper_id and b.s2_paper_id and a.s2_paper_id == b.s2_paper_id:
        return "exact_s2_paper_id", 0.98
    if a.isbn and b.isbn and a.isbn == b.isbn:
        # Guard against merging distinct chapters in an edited volume sharing one ISBN
        tsim = _title_similarity(a, b)
        asim = _author_similarity(a, b)
        same_page = bool(a.start_page and b.start_page and a.start_page == b.start_page)
        if tsim >= 0.70 or (asim is not None and asim >= 0.80 and same_page):
            return "exact_isbn", 0.96
    return None, 0.0


def _evaluate_profiles(
    a: _DedupProfile,
    b: _DedupProfile,
    *,
    auto_merge_threshold: float = DEFAULT_AUTO_MERGE_THRESHOLD,
    gray_zone_threshold: float = DEFAULT_GRAY_ZONE_THRESHOLD,
) -> PairEvaluation:
    """Evaluate two normalized profiles under ASySD hard vetoes + composite 3-zone policy."""
    # Check hard ID vetoes first (distinct valid DOIs/PMIDs/YÖK numbers override everything)
    id_veto = _check_hard_vetoes(a, b, has_exact_id=True)
    if id_veto is not None:
        return PairEvaluation(
            decision="distinct",
            score=0.0,
            match_rule="hard_veto",
            veto_reason=id_veto,
        )

    exact_rule, exact_score = _exact_id_match_rule(a, b)
    if exact_rule is not None:
        return PairEvaluation(
            decision="auto_merge",
            score=exact_score,
            match_rule=exact_rule,
            is_exact_id=True,
            components={"exact_id": exact_score},
        )

    # Non-ID hard vetoes (editorial asymmetry, generic editorial guard, distinct vol/page, parts)
    veto = _check_hard_vetoes(a, b, has_exact_id=False)
    if veto is not None:
        return PairEvaluation(
            decision="distinct",
            score=0.0,
            match_rule="hard_veto",
            veto_reason=veto,
        )

    title_sim = _title_similarity(a, b)
    author_sim = _author_similarity(a, b)
    year_sim, year_diff = _year_similarity(a, b)
    venue_sim = _venue_similarity(a, b)
    page_abs_sim = _page_abstract_similarity(a, b)

    components: dict[str, float] = {"title": round(title_sim, 4)}
    if author_sim is not None:
        components["author"] = round(author_sim, 4)
    if year_sim is not None:
        components["year"] = round(year_sim, 4)
    if venue_sim is not None:
        components["venue"] = round(venue_sim, 4)
    if page_abs_sim is not None:
        components["page_abstract"] = round(page_abs_sim, 4)

    # Bilingual TR<->EN dual-title detection via (year, volume, start_page) + author match
    if (
        title_sim < 0.75
        and a.volume
        and b.volume
        and a.volume == b.volume
        and a.start_page
        and b.start_page
        and a.start_page == b.start_page
        and year_diff is not None
        and year_diff <= 1
        and author_sim is not None
        and author_sim >= 0.50
    ):
        bilingual_signal = (
            a.has_tr_diacritics != b.has_tr_diacritics
            or (a.language is not None and b.language is not None and a.language != b.language)
        )
        venue_compatible = (
            venue_sim is None
            or venue_sim >= 0.35
            or bilingual_signal
        )
        if venue_compatible and (bilingual_signal or (venue_sim is not None and venue_sim >= 0.65)):
            gz_score = round(0.86 if (venue_sim is not None and venue_sim >= 0.65) else 0.82, 4)
            return PairEvaluation(
                decision="gray_zone",
                score=gz_score,
                match_rule="bilingual_vol_page_gray_zone",
                components=components,
            )

    # Composite weighted score renormalized across available bibliographic signals
    weight_sum = 0.45
    weighted_total = 0.45 * title_sim

    if author_sim is not None:
        weight_sum += 0.25
        weighted_total += 0.25 * author_sim

    if year_sim is not None:
        weight_sum += 0.10
        weighted_total += 0.10 * year_sim

    # Preprint<->VoR naturally change venue (e.g. arXiv -> Nature), so do not penalize venue diff
    if venue_sim is not None and not (a.is_preprint != b.is_preprint):
        weight_sum += 0.10
        weighted_total += 0.10 * venue_sim

    if page_abs_sim is not None:
        weight_sum += 0.10
        weighted_total += 0.10 * page_abs_sim

    composite = weighted_total / weight_sum if weight_sum > 0 else 0.0

    # When author metadata is missing on at least one side, require strong title evidence
    if author_sim is None:
        if title_sim >= 0.95 and (year_diff is None or year_diff <= 1):
            composite = min(composite, 0.94)
        else:
            composite = min(composite, 0.88)

    # Large year gap (> 1, or > 3 for preprint<->VoR) cannot auto-merge without a shared ID
    max_auto_year_gap = 3 if (a.is_preprint != b.is_preprint) else 1
    if year_diff is not None and year_diff > max_auto_year_gap:
        composite = min(composite, max(0.0, gray_zone_threshold - 0.05) if year_diff > 3 else 0.85)

    # Unlinked Preprint<->VoR without shared DOI/arXiv ID goes to gray_zone for safe review
    if a.is_preprint != b.is_preprint and composite >= gray_zone_threshold:
        capped = round(min(composite, auto_merge_threshold - 0.02), 4)
        return PairEvaluation(
            decision="gray_zone",
            score=capped,
            match_rule="unlinked_preprint_vor_gray_zone",
            components=components,
        )

    score = round(min(1.0, max(0.0, composite)), 4)

    # Non-ID auto-merge requires substantive title (>=4 tokens, or editorial/short exact biblio)
    min_tokens = min(len(a.title_tokens), len(b.title_tokens))
    short_biblio_ok = (
        min_tokens >= 1
        and title_sim >= 0.98
        and author_sim is not None
        and author_sim >= 0.85
        and bool(a.volume and b.volume and a.volume == b.volume)
        and bool(a.start_page and b.start_page and a.start_page == b.start_page)
        and (year_diff is None or year_diff == 0)
    )
    can_auto_merge = (
        score >= auto_merge_threshold
        and title_sim >= 0.88
        and (min_tokens >= 4 or short_biblio_ok)
        and (author_sim is None or author_sim >= 0.50)
        and (year_diff is None or year_diff <= 1)
    )
    if can_auto_merge:
        return PairEvaluation(
            decision="auto_merge",
            score=score,
            match_rule="composite_score",
            components=components,
        )

    if score >= gray_zone_threshold and (
        title_sim >= 0.65 or (author_sim is not None and author_sim >= 0.50)
    ):
        return PairEvaluation(
            decision="gray_zone",
            score=score,
            match_rule="composite_gray_zone",
            components=components,
        )

    return PairEvaluation(
        decision="distinct",
        score=score,
        match_rule="below_threshold",
        components=components,
    )


def evaluate_pair(
    a: ProviderRecord | SourceRecord,
    b: ProviderRecord | SourceRecord,
    *,
    auto_merge_threshold: float = DEFAULT_AUTO_MERGE_THRESHOLD,
    gray_zone_threshold: float = DEFAULT_GRAY_ZONE_THRESHOLD,
) -> PairEvaluation:
    """Evaluate two ``ProviderRecord`` or ``SourceRecord`` objects under ASySD rules."""
    return _evaluate_profiles(
        _build_profile(a, 0),
        _build_profile(b, 1),
        auto_merge_threshold=auto_merge_threshold,
        gray_zone_threshold=gray_zone_threshold,
    )


# ---------------------------------------------------------------------------
# 6-Key O(N log N) Blocking Index
# ---------------------------------------------------------------------------


def _block_keys_for_profile(
    profile: _DedupProfile,
    token_df: Counter[str],
) -> tuple[list[tuple[Any, ...]], list[tuple[Any, ...]]]:
    """Return ``(id_block_keys, fuzzy_block_keys)`` across all 6 ASySD blocking strategies."""
    id_keys: list[tuple[Any, ...]] = []
    fuzzy_keys: list[tuple[Any, ...]] = []

    # Block 1: Normalized DOI (+ linked VoR/preprint DOIs)
    if profile.doi:
        id_keys.append(("b1_doi", profile.doi))
    for ldoi in profile.linked_dois:
        if ldoi != profile.doi:
            id_keys.append(("b1_doi", ldoi))

    # Block 2: Persistent external IDs (PMID / PMCID / ISBN / YÖK / TR Dizin / DergiPark / OA / S2)
    if profile.pmid:
        id_keys.append(("b2_pmid", profile.pmid))
    if profile.pmcid:
        id_keys.append(("b2_pmcid", profile.pmcid))
    if profile.isbn:
        id_keys.append(("b2_isbn", profile.isbn))
    if profile.yok_thesis_no:
        id_keys.append(("b2_yok", profile.yok_thesis_no))
    if profile.trdizin_id:
        id_keys.append(("b2_trdizin", profile.trdizin_id))
    if profile.dergipark_oai_id:
        id_keys.append(("b2_dergipark", profile.dergipark_oai_id))
    if profile.openalex_id:
        id_keys.append(("b2_openalex", profile.openalex_id))
    if profile.s2_paper_id:
        id_keys.append(("b2_s2", profile.s2_paper_id))

    # Block 3: Version-stripped arXiv base ID & linked VoR bridge
    if profile.arxiv_base:
        id_keys.append(("b3_arxiv", profile.arxiv_base))
    for ldoi in profile.linked_dois:
        id_keys.append(("b3_vor", ldoi))

    # Block 4: (year_bucket, folded_first_author_surname[:4], top-3 rare title tokens)
    surname4 = profile.first_author_surname[:4]
    unique_content = sorted(
        set(profile.content_tokens),
        key=lambda tok: (token_df.get(tok, 1), tok),
    )
    top3_rare = unique_content[:3]

    if top3_rare:
        if profile.year is not None:
            # 2-bucket trick (y, y-1) guarantees collision for any |yA - yB| <= 1
            for yb in (profile.year, profile.year - 1):
                for tok in top3_rare:
                    fuzzy_keys.append(("b4_yat", yb, surname4, tok))
            if len(top3_rare) >= 2:
                pair2 = tuple(sorted(top3_rare[:2]))
                fuzzy_keys.append(("b4_yt2", profile.year, pair2))
                fuzzy_keys.append(("b4_yt2", profile.year - 1, pair2))
        else:
            for tok in top3_rare:
                fuzzy_keys.append(("b4_ny_at", surname4, tok))
        if len(top3_rare) >= 2:
            # Catches year-missing or preprint->VoR +/-3yr matches sharing surname + 2 rare tokens
            fuzzy_keys.append(("b4_ar2", surname4, tuple(sorted(top3_rare[:2]))))
    elif profile.title_norm:
        # Short / generic titles still block on exact title + surname + year
        fuzzy_keys.append(("b4_short", profile.year, surname4, profile.title_norm))

    # Block 5: (year_bucket, volume, start_page) — catches bilingual TR<->EN dual titles
    if profile.year is not None and profile.volume and profile.start_page:
        fuzzy_keys.append(("b5_yvp", profile.year, profile.volume, profile.start_page))
        fuzzy_keys.append(("b5_yvp", profile.year - 1, profile.volume, profile.start_page))

    # Block 6: Deterministic 3-gram MinHash LSH bands (4 bands x 4 hashes)
    for band_idx, band_sig in enumerate(profile.minhash_bands):
        fuzzy_keys.append(("b6_mh", band_idx, band_sig))
        if surname4:
            fuzzy_keys.append(("b6_mha", surname4, band_idx, band_sig))

    return id_keys, fuzzy_keys


def _emit_bucket_pairs(
    bucket: list[int],
    *,
    exhaustive_cap: int,
    out_pairs: set[tuple[int, int]],
) -> None:
    size = len(bucket)
    if size < 2:
        return
    if size <= exhaustive_cap:
        for i in range(size):
            u = bucket[i]
            for j in range(i + 1, size):
                v = bucket[j]
                out_pairs.add((u, v) if u < v else (v, u))
    else:
        # Bounded star + sliding window prevents quadratic blowup on adversarial identical buckets
        anchor = bucket[0]
        for j in range(1, size):
            v = bucket[j]
            out_pairs.add((anchor, v) if anchor < v else (v, anchor))
            prev = bucket[j - 1]
            out_pairs.add((prev, v) if prev < v else (v, prev))


def _generate_candidate_pairs(profiles: Sequence[_DedupProfile]) -> set[tuple[int, int]]:
    token_df: Counter[str] = Counter()
    for p in profiles:
        for tok in set(p.content_tokens):
            token_df[tok] += 1

    id_buckets: dict[tuple[Any, ...], list[int]] = defaultdict(list)
    fuzzy_buckets: dict[tuple[Any, ...], list[int]] = defaultdict(list)

    for p in profiles:
        id_keys, fuzzy_keys = _block_keys_for_profile(p, token_df)
        for k in id_keys:
            id_buckets[k].append(p.index)
        for k in fuzzy_keys:
            fuzzy_buckets[k].append(p.index)

    pairs: set[tuple[int, int]] = set()
    for bucket in id_buckets.values():
        _emit_bucket_pairs(bucket, exhaustive_cap=_MAX_ID_BUCKET_EXHAUSTIVE, out_pairs=pairs)
    for bucket in fuzzy_buckets.values():
        _emit_bucket_pairs(bucket, exhaustive_cap=_MAX_NON_ID_BUCKET_EXHAUSTIVE, out_pairs=pairs)
    return pairs


# ---------------------------------------------------------------------------
# Diameter-Guarded Union-Find Clustering
# ---------------------------------------------------------------------------


def _eval_signature(p: _DedupProfile) -> tuple[Any, ...]:
    """Exact equivalence key covering every field read by ``_evaluate_profiles`` and vetoes."""
    return (
        p.doi,
        p.linked_dois,
        p.pmid,
        p.pmcid,
        p.arxiv_base,
        p.yok_thesis_no,
        p.trdizin_id,
        p.dergipark_oai_id,
        p.openalex_id,
        p.s2_paper_id,
        p.isbn,
        p.title_norm,
        p.author_surnames,
        p.first_author_surname,
        p.year,
        p.venue_norm,
        p.volume,
        p.start_page,
        p.abstract_tokens,
        p.is_preprint,
        p.is_editorial_or_notice,
        p.is_generic_editorial,
        p.part_marker,
        p.language,
        p.has_tr_diacritics,
    )


def _profile_has_any_id(p: _DedupProfile) -> bool:
    return bool(
        p.doi
        or p.linked_dois
        or p.arxiv_base
        or p.pmid
        or p.pmcid
        or p.yok_thesis_no
        or p.trdizin_id
        or p.dergipark_oai_id
        or p.openalex_id
        or p.s2_paper_id
        or p.isbn
    )


def _profile_has_veto_meta(p: _DedupProfile) -> bool:
    return bool(
        p.is_editorial_or_notice
        or p.is_generic_editorial
        or p.part_marker
        or (p.volume and p.start_page)
    )


def _has_potential_exact_id(a: _DedupProfile, b: _DedupProfile) -> bool:
    if a.doi and b.doi and a.doi == b.doi:
        return True
    if _are_linked_preprint_vor(a, b):
        return True
    if a.pmid and b.pmid and a.pmid == b.pmid:
        return True
    if a.pmcid and b.pmcid and a.pmcid == b.pmcid:
        return True
    if a.yok_thesis_no and b.yok_thesis_no and a.yok_thesis_no == b.yok_thesis_no:
        return True
    if a.trdizin_id and b.trdizin_id and a.trdizin_id == b.trdizin_id:
        return True
    if a.dergipark_oai_id and b.dergipark_oai_id and a.dergipark_oai_id == b.dergipark_oai_id:
        return True
    if a.openalex_id and b.openalex_id and a.openalex_id == b.openalex_id:
        return True
    if a.s2_paper_id and b.s2_paper_id and a.s2_paper_id == b.s2_paper_id:
        return True
    return bool(a.isbn and b.isbn and a.isbn == b.isbn)


def _common_prefix_len(a: str, b: str) -> int:
    limit = len(a) if len(a) <= len(b) else len(b)
    if limit == 0 or a[0] != b[0]:
        return 0
    # Fast binary search on slice equality (C-level memcmp)
    lo, hi = 1, limit
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if a[:mid] == b[:mid]:
            lo = mid
        else:
            hi = mid - 1
    return lo


def _jaro_winkler_prefix_lb(cp: int, len_a: int, len_b: int) -> float:
    """Return a mathematically sound lower bound on ``jaro_winkler(a, b)`` from prefix length.

    For any two strings sharing a common prefix of length ``cp > 0``, greedy Jaro matching pairs
    each prefix position ``0 <= i < cp`` with itself and zero transpositions among those ``cp``
    characters. Hence total matches ``m >= cp`` and half-transpositions ``t <= (m - cp) / 2``,
    giving ``jaro(a, b) >= (c * m + cp / (2 * m) + 0.5) / 3`` where ``c = 1/len_a + 1/len_b``.
    Minimizing this strictly convex function over ``m >= cp`` yields an exact closed-form lower
    bound that is non-decreasing in ``cp`` and non-increasing in ``len_a`` and ``len_b``.
    """
    if cp <= 0 or len_a <= 0 or len_b <= 0:
        return 0.0
    c = (1.0 / len_a) + (1.0 / len_b)
    two_c_cp = 2.0 * c * cp
    if two_c_cp >= 1.0:
        jaro_lb = ((cp / len_a) + (cp / len_b) + 1.0) / 3.0
    else:
        jaro_lb = (math.sqrt(two_c_cp) + 0.5) / 3.0
    pref = cp if cp < 4 else 4
    return min(1.0, jaro_lb + (pref * 0.1) * (1.0 - jaro_lb))


def _apply_composite_caps(
    title_v: float,
    venue_w: float,
    base_weighted: float,
    weight_sum: float,
    *,
    author_sim: float | None,
    year_diff: int | None,
    preprint_diff: bool,
    auto_merge_threshold: float,
    gray_zone_threshold: float,
    eps: float = 0.0,
) -> float:
    comp = (0.45 * title_v + base_weighted + venue_w) / weight_sum if weight_sum > 0 else 0.0
    if author_sim is None:
        if title_v >= 0.95 and (year_diff is None or year_diff <= 1):
            comp = min(comp, 0.94)
        else:
            comp = min(comp, 0.88)
    max_auto_year_gap = 3 if preprint_diff else 1
    if year_diff is not None and year_diff > max_auto_year_gap:
        comp = min(
            comp,
            max(0.0, gray_zone_threshold - 0.05) if year_diff > 3 else 0.85,
        )
    if preprint_diff and comp >= gray_zone_threshold:
        comp = min(comp, auto_merge_threshold - 0.02)
    comp += eps
    return round(min(1.0, max(0.0, comp)), 4)


def _fast_diameter_bounds(
    a: _DedupProfile,
    b: _DedupProfile,
    *,
    auto_merge_threshold: float,
    gray_zone_threshold: float,
    skip_exact_id_check: bool = False,
) -> tuple[float, float] | None:
    """Return sound ``(score_lb, score_ub)`` on non-ID composite score without ``jaro_winkler``.

    Returns ``None`` whenever an exact-ID match, subtitle-truncation boost, non-monotone custom
    preprint cap threshold, or bilingual volume/page gray-zone rule could apply (forcing exact
    ``_evaluate_profiles``).
    """
    if not skip_exact_id_check and _has_potential_exact_id(a, b):
        return None
    preprint_diff = a.is_preprint != b.is_preprint
    if preprint_diff and (
        auto_merge_threshold - 0.02 < gray_zone_threshold
        or auto_merge_threshold - 0.02 < 0.0
        or auto_merge_threshold - 0.02 > 1.0
    ):
        return None

    ta = a.title_norm
    tb = b.title_norm
    exact_title = False
    if not ta or not tb:
        title_lb = 0.0
        title_ub = 0.0
        exact_title = True
    elif ta == tb:
        title_lb = 1.0
        title_ub = 1.0
        exact_title = True
    else:
        ac = a.title_compact or ta.replace(" ", "")
        bc = b.title_compact or tb.replace(" ", "")
        if ac == bc and len(ac) >= 12:
            title_lb = 0.99
            title_ub = 0.99
            exact_title = True
        else:
            la = len(ta)
            lb = len(tb)
            if la <= lb:
                short_str, long_str = ta, tb
                short_len, long_len = la, lb
            else:
                short_str, long_str = tb, ta
                short_len, long_len = lb, la
            len_ratio = short_len / long_len
            if short_len >= 24 and len_ratio >= 0.65 and long_str.startswith(short_str + " "):
                return None

            sa = a.title_token_set
            sb = b.title_token_set
            if sa and sb:
                inter = len(sa & sb)
                jac = (inter / (len(sa) + len(sb) - inter)) if inter else 0.0
            else:
                jac = _token_jaccard(a.title_tokens, b.title_tokens)

            cp = _common_prefix_len(ta, tb)
            pref = cp if cp < 4 else 4
            jaro_ub = (2.0 + len_ratio) / 3.0
            jw_ub = min(1.0, jaro_ub + (pref * 0.1) * (1.0 - jaro_ub))
            title_ub = 0.5 * jw_ub + 0.5 * jac

            jw_lb = _jaro_winkler_prefix_lb(cp, la, lb)
            title_lb = 0.5 * jw_lb + 0.5 * jac

    author_sim = _author_similarity(a, b)
    year_sim, year_diff = _year_similarity(a, b)
    page_abs_sim = _page_abstract_similarity(a, b)

    # Bilingual vol/page rule can yield 0.82-0.86 even when title_sim < 0.75
    if (
        title_lb < 0.75
        and a.volume
        and b.volume
        and a.volume == b.volume
        and a.start_page
        and b.start_page
        and a.start_page == b.start_page
        and year_diff is not None
        and year_diff <= 1
        and author_sim is not None
        and author_sim >= 0.50
    ):
        return None

    weight_sum = 0.45
    base_weighted = 0.0
    if author_sim is not None:
        weight_sum += 0.25
        base_weighted += 0.25 * author_sim
    if year_sim is not None:
        weight_sum += 0.10
        base_weighted += 0.10 * year_sim
    venue_lb = 0.0
    venue_ub = 0.0
    has_venue_w = bool(a.venue_norm and b.venue_norm and not preprint_diff)
    if has_venue_w:
        weight_sum += 0.10
        venue_ub = 0.10
        venue_lb = 0.10 if a.venue_norm == b.venue_norm else 0.0
    if page_abs_sim is not None:
        weight_sum += 0.10
        base_weighted += 0.10 * page_abs_sim

    title_lb_safe = title_lb if exact_title else max(0.0, title_lb - 1e-12)
    title_ub_safe = title_ub if exact_title else min(1.0, title_ub + 1e-12)

    score_lb = _apply_composite_caps(
        title_lb_safe,
        venue_lb,
        base_weighted,
        weight_sum,
        author_sim=author_sim,
        year_diff=year_diff,
        preprint_diff=preprint_diff,
        auto_merge_threshold=auto_merge_threshold,
        gray_zone_threshold=gray_zone_threshold,
        eps=-1e-12,
    )
    score_ub = _apply_composite_caps(
        title_ub_safe,
        venue_ub,
        base_weighted,
        weight_sum,
        author_sim=author_sim,
        year_diff=year_diff,
        preprint_diff=preprint_diff,
        auto_merge_threshold=auto_merge_threshold,
        gray_zone_threshold=gray_zone_threshold,
        eps=1e-12,
    )
    return score_lb, score_ub


class _DiameterGuardedUnionFind:
    """Disjoint-set forest refusing merges that violate hard vetoes or diameter floor."""

    def __init__(self, n: int, profiles: Sequence[_DedupProfile] | None = None) -> None:
        self.parent = list(range(n))
        self.members: dict[int, list[int]] = {i: [i] for i in range(n)}
        self.edge_rules: dict[int, list[tuple[str, float]]] = {i: [] for i in range(n)}
        self.unique_reps: dict[int, dict[tuple[Any, ...], int]] = {}
        self.unique_rep_indices: dict[int, list[int]] = {}
        self.pmids: dict[int, set[str]] = {}
        self.yok_nos: dict[int, set[str]] = {}
        self.has_any_id: dict[int, bool] = {}
        self.has_veto_meta: dict[int, bool] = {}
        self.lcp: dict[int, str] = {}
        self.max_title_len: dict[int, int] = {}
        self.common_title_tokens: dict[int, frozenset[str]] = {}
        self.max_title_tokens: dict[int, int] = {}
        self.uniform_title: dict[int, str | None] = {}
        self.preprint_flag: dict[int, bool | None] = {}
        self.has_authors: dict[int, bool | None] = {}
        self.common_authors: dict[int, frozenset[str]] = {}
        self.max_authors: dict[int, int] = {}
        self.uniform_first_author: dict[int, str | None] = {}
        self.has_year: dict[int, bool | None] = {}
        self.min_year: dict[int, int] = {}
        self.max_year: dict[int, int] = {}
        self.has_venue: dict[int, bool | None] = {}
        self.uniform_venue: dict[int, str | None] = {}
        self.has_any_page_abs: dict[int, bool] = {}
        if profiles is not None:
            self._init_profile_meta(profiles)

    def _init_profile_meta(self, profiles: Sequence[_DedupProfile]) -> None:
        if self.unique_reps:
            return
        for i, p in enumerate(profiles):
            self.unique_reps[i] = {_eval_signature(p): i}
            self.unique_rep_indices[i] = [i]
            self.pmids[i] = {p.pmid} if p.pmid else set()
            self.yok_nos[i] = {p.yok_thesis_no} if p.yok_thesis_no else set()
            self.has_any_id[i] = _profile_has_any_id(p)
            self.has_veto_meta[i] = _profile_has_veto_meta(p)
            self.lcp[i] = p.title_norm
            self.max_title_len[i] = len(p.title_norm)
            toks = p.title_token_set or frozenset(p.title_tokens)
            self.common_title_tokens[i] = toks
            self.max_title_tokens[i] = len(toks)
            self.uniform_title[i] = p.title_norm
            self.preprint_flag[i] = p.is_preprint
            self.has_authors[i] = bool(p.author_surnames)
            auths = p.author_surname_set or frozenset(p.author_surnames)
            self.common_authors[i] = auths
            self.max_authors[i] = len(auths)
            self.uniform_first_author[i] = p.first_author_surname
            self.has_year[i] = p.year is not None
            yr = p.year if p.year is not None else 0
            self.min_year[i] = yr
            self.max_year[i] = yr
            self.has_venue[i] = bool(p.venue_norm)
            self.uniform_venue[i] = p.venue_norm
            self.has_any_page_abs[i] = bool(p.start_page) or len(p.abstract_tokens) >= 8

    def find(self, x: int) -> int:
        root = x
        while self.parent[root] != root:
            root = self.parent[root]
        while self.parent[x] != root:
            nxt = self.parent[x]
            self.parent[x] = root
            x = nxt
        return root

    def _cluster_diameter_certified(
        self,
        ru: int,
        rv: int,
        *,
        diameter_threshold: float,
        auto_merge_threshold: float,
        gray_zone_threshold: float,
    ) -> float | None:
        """Return a sound cluster-wide score lower bound ``>= diameter_threshold`` if certified.

        Returns ``None`` whenever any ID/veto/bilingual rule could apply, a cluster mixes
        preprint/author/year presence, or the cluster-wide lower bound is below
        ``diameter_threshold`` (deferring to the exact ``unique_reps(ru) x unique_reps(rv)`` loop).
        """
        if self.has_any_id[ru] and self.has_any_id[rv]:
            return None
        if self.has_veto_meta[ru] or self.has_veto_meta[rv]:
            return None
        pf_u, pf_v = self.preprint_flag[ru], self.preprint_flag[rv]
        if pf_u is None or pf_v is None:
            return None
        preprint_diff = pf_u != pf_v
        if preprint_diff and (
            auto_merge_threshold - 0.02 < gray_zone_threshold
            or auto_merge_threshold - 0.02 < 0.0
            or auto_merge_threshold - 0.02 > 1.0
        ):
            return None

        ha_u, ha_v = self.has_authors[ru], self.has_authors[rv]
        hy_u, hy_v = self.has_year[ru], self.has_year[rv]
        if ha_u is None or ha_v is None or hy_u is None or hy_v is None:
            return None

        ut_u, ut_v = self.uniform_title[ru], self.uniform_title[rv]
        if ut_u is not None and ut_u == ut_v:
            title_lb = 1.0 if ut_u else 0.0
            exact_title = True
        else:
            cp_uv = _common_prefix_len(self.lcp[ru], self.lcp[rv])
            jw_lb = _jaro_winkler_prefix_lb(
                cp_uv, self.max_title_len[ru], self.max_title_len[rv]
            )
            k_common = len(self.common_title_tokens[ru] & self.common_title_tokens[rv])
            denom = self.max_title_tokens[ru] + self.max_title_tokens[rv] - k_common
            jac_lb = (k_common / denom) if (k_common and denom > 0) else 0.0
            # Cap at 0.99 when titles are not guaranteed identical (compact-title equality -> 0.99)
            title_lb = min(0.99, 0.5 * jw_lb + 0.5 * jac_lb)
            exact_title = False

        weight_sum = 0.45
        base_weighted = 0.0

        author_sim_lb: float | None = None
        if ha_u and ha_v:
            k_a = len(self.common_authors[ru] & self.common_authors[rv])
            denom_a = self.max_authors[ru] + self.max_authors[rv] - k_a
            jac_a_lb = (k_a / denom_a) if (k_a and denom_a > 0) else 0.0
            ufa_u, ufa_v = self.uniform_first_author[ru], self.uniform_first_author[rv]
            first_a_lb = 1.0 if (ufa_u and ufa_u == ufa_v) else 0.0
            author_sim_lb = 0.6 * jac_a_lb + 0.4 * first_a_lb
            weight_sum += 0.25
            base_weighted += 0.25 * author_sim_lb

        max_ydiff: int | None = None
        if hy_u and hy_v:
            d1 = abs(self.max_year[ru] - self.min_year[rv])
            d2 = abs(self.max_year[rv] - self.min_year[ru])
            max_ydiff = d1 if d1 >= d2 else d2
            if max_ydiff > 3 and (gray_zone_threshold - 0.05) > 0.85:
                return None
            if max_ydiff == 0:
                year_lb = 1.0
            elif max_ydiff == 1:
                year_lb = 0.6
            elif max_ydiff <= 3 and preprint_diff:
                year_lb = 0.4
            else:
                year_lb = 0.0
            weight_sum += 0.10
            base_weighted += 0.10 * year_lb

        venue_w = 0.0
        if not preprint_diff:
            hv_u, hv_v = self.has_venue[ru], self.has_venue[rv]
            if hv_u is True and hv_v is True:
                weight_sum += 0.10
                uv_u, uv_v = self.uniform_venue[ru], self.uniform_venue[rv]
                if uv_u and uv_u == uv_v:
                    venue_w = 0.10
            elif hv_u is not False and hv_v is not False:
                # Mixed venue presence: S / (w + 0.10) <= min(S / w, (S + 0.10 * v) / (w + 0.10))
                weight_sum += 0.10

        if self.has_any_page_abs[ru] and self.has_any_page_abs[rv]:
            # Sound lower bound for any page/abstract score in [0, 1] or None: add 0.10 to denom
            weight_sum += 0.10

        score_lb = _apply_composite_caps(
            title_lb if exact_title else max(0.0, title_lb - 1e-12),
            venue_w,
            base_weighted,
            weight_sum,
            author_sim=author_sim_lb,
            year_diff=max_ydiff,
            preprint_diff=preprint_diff,
            auto_merge_threshold=auto_merge_threshold,
            gray_zone_threshold=gray_zone_threshold,
            eps=-1e-12,
        )
        if score_lb >= diameter_threshold:
            return score_lb
        return None

    def try_union(
        self,
        u: int,
        v: int,
        ev: PairEvaluation,
        *,
        profiles: Sequence[_DedupProfile],
        eval_cache: dict[tuple[int, int], PairEvaluation],
        diameter_threshold: float,
        auto_merge_threshold: float,
        gray_zone_threshold: float,
    ) -> tuple[bool, float]:
        """Attempt to union clusters of ``u`` and ``v`` with lossless complete-linkage guard."""
        if not self.unique_reps:
            self._init_profile_meta(profiles)

        ru, rv = self.find(u), self.find(v)
        if ru == rv:
            return True, ev.score

        check_u = self.unique_rep_indices[ru]
        check_v = self.unique_rep_indices[rv]
        pair_count = len(check_u) * len(check_v)
        min_cross = ev.score

        if pair_count > _EXACT_DIAMETER_PAIR_CAP:
            # O(1) cluster-level hard-veto short-circuits for disjoint PMID / YÖK numbers
            pmids_u, pmids_v = self.pmids[ru], self.pmids[rv]
            if pmids_u and pmids_v and pmids_u != pmids_v:
                return False, 0.0
            yok_u, yok_v = self.yok_nos[ru], self.yok_nos[rv]
            if yok_u and yok_v and yok_u != yok_v:
                return False, 0.0

        cert_lb = (
            self._cluster_diameter_certified(
                ru,
                rv,
                diameter_threshold=diameter_threshold,
                auto_merge_threshold=auto_merge_threshold,
                gray_zone_threshold=gray_zone_threshold,
            )
            if pair_count > 4
            else None
        )
        if cert_lb is not None:
            if cert_lb < min_cross:
                min_cross = cert_lb
        else:
            use_fast_bounds = pair_count > _EXACT_DIAMETER_PAIR_CAP
            no_exact_ids_possible = not (self.has_any_id[ru] and self.has_any_id[rv])
            no_vetoes_possible = no_exact_ids_possible and not (
                self.has_veto_meta[ru] or self.has_veto_meta[rv]
            )

            for a_idx in check_u:
                for b_idx in check_v:
                    key = (a_idx, b_idx) if a_idx < b_idx else (b_idx, a_idx)
                    cross_ev = eval_cache.get(key)
                    if cross_ev is None:
                        pa, pb = profiles[key[0]], profiles[key[1]]
                        if use_fast_bounds:
                            bounds = _fast_diameter_bounds(
                                pa,
                                pb,
                                auto_merge_threshold=auto_merge_threshold,
                                gray_zone_threshold=gray_zone_threshold,
                                skip_exact_id_check=no_exact_ids_possible,
                            )
                            if bounds is not None:
                                lb, ub = bounds
                                if lb >= diameter_threshold:
                                    if (
                                        not no_vetoes_possible
                                        and _check_hard_vetoes(pa, pb, has_exact_id=False)
                                        is not None
                                    ):
                                        return False, 0.0
                                    if lb < min_cross:
                                        min_cross = lb
                                    continue
                                if ub < diameter_threshold:
                                    # Rejecting pair (O(1) event): exact eval yields exact score
                                    cross_ev = _evaluate_profiles(
                                        pa,
                                        pb,
                                        auto_merge_threshold=auto_merge_threshold,
                                        gray_zone_threshold=gray_zone_threshold,
                                    )
                                    eval_cache[key] = cross_ev
                                    if cross_ev.veto_reason is not None:
                                        return False, 0.0
                                    return False, cross_ev.score
                        cross_ev = _evaluate_profiles(
                            pa,
                            pb,
                            auto_merge_threshold=auto_merge_threshold,
                            gray_zone_threshold=gray_zone_threshold,
                        )
                        eval_cache[key] = cross_ev
                    if cross_ev.veto_reason is not None:
                        return False, 0.0
                    if not cross_ev.is_exact_id and cross_ev.score < diameter_threshold:
                        return False, cross_ev.score
                    if cross_ev.score < min_cross:
                        min_cross = cross_ev.score

        # Deterministic root selection: always attach larger root index to smaller root index
        keep, drop = (ru, rv) if ru < rv else (rv, ru)
        self.parent[drop] = keep
        self.members[keep].extend(self.members.pop(drop))
        self.members[keep].sort()
        self.edge_rules[keep].extend(self.edge_rules.pop(drop))
        self.edge_rules[keep].append((ev.match_rule, ev.score))
        self.pmids[keep].update(self.pmids.pop(drop))
        self.yok_nos[keep].update(self.yok_nos.pop(drop))
        self.has_any_id[keep] = self.has_any_id[keep] or self.has_any_id.pop(drop)
        self.has_veto_meta[keep] = self.has_veto_meta[keep] or self.has_veto_meta.pop(drop)
        lcp_keep = self.lcp[keep]
        lcp_drop = self.lcp.pop(drop)
        if lcp_keep != lcp_drop:
            cp_merge = _common_prefix_len(lcp_keep, lcp_drop)
            self.lcp[keep] = lcp_keep[:cp_merge]
        max_len_drop = self.max_title_len.pop(drop)
        if max_len_drop > self.max_title_len[keep]:
            self.max_title_len[keep] = max_len_drop
        self.common_title_tokens[keep] = (
            self.common_title_tokens[keep] & self.common_title_tokens.pop(drop)
        )
        max_tok_drop = self.max_title_tokens.pop(drop)
        if max_tok_drop > self.max_title_tokens[keep]:
            self.max_title_tokens[keep] = max_tok_drop
        drop_utitle = self.uniform_title.pop(drop)
        if self.uniform_title[keep] != drop_utitle:
            self.uniform_title[keep] = None
        drop_pf = self.preprint_flag.pop(drop)
        if self.preprint_flag[keep] != drop_pf:
            self.preprint_flag[keep] = None
        drop_ha = self.has_authors.pop(drop)
        if self.has_authors[keep] != drop_ha:
            self.has_authors[keep] = None
        self.common_authors[keep] = self.common_authors[keep] & self.common_authors.pop(drop)
        max_auth_drop = self.max_authors.pop(drop)
        if max_auth_drop > self.max_authors[keep]:
            self.max_authors[keep] = max_auth_drop
        drop_ufa = self.uniform_first_author.pop(drop)
        if self.uniform_first_author[keep] != drop_ufa:
            self.uniform_first_author[keep] = None
        drop_hy = self.has_year.pop(drop)
        if self.has_year[keep] != drop_hy:
            self.has_year[keep] = None
        min_yr_drop = self.min_year.pop(drop)
        if min_yr_drop < self.min_year[keep]:
            self.min_year[keep] = min_yr_drop
        max_yr_drop = self.max_year.pop(drop)
        if max_yr_drop > self.max_year[keep]:
            self.max_year[keep] = max_yr_drop
        drop_hv = self.has_venue.pop(drop)
        if self.has_venue[keep] != drop_hv:
            self.has_venue[keep] = None
        drop_uv = self.uniform_venue.pop(drop)
        if self.uniform_venue[keep] != drop_uv:
            self.uniform_venue[keep] = None
        self.has_any_page_abs[keep] = self.has_any_page_abs[keep] or self.has_any_page_abs.pop(drop)
        drop_reps = self.unique_reps.pop(drop)
        self.unique_rep_indices.pop(drop)
        keep_reps = self.unique_reps[keep]
        changed = False
        for sig, idx in drop_reps.items():
            prev = keep_reps.get(sig)
            if prev is None or idx < prev:
                keep_reps[sig] = idx
                changed = True
        if changed:
            self.unique_rep_indices[keep] = sorted(keep_reps.values())
        return True, min_cross


def deduplicate_records(
    records: Sequence[ProviderRecord | SourceRecord],
    *,
    auto_merge_threshold: float = DEFAULT_AUTO_MERGE_THRESHOLD,
    gray_zone_threshold: float = DEFAULT_GRAY_ZONE_THRESHOLD,
    diameter_threshold: float = DEFAULT_DIAMETER_THRESHOLD,
) -> DedupRunResult:
    """Run O(N log N) ASySD 6-key blocking + diameter-guarded Union-Find clustering.

    Clusters are returned sorted deterministically by each cluster's earliest member index
    (preserving round-robin provider merge order).
    """
    n = len(records)
    if n == 0:
        return DedupRunResult()

    profiles = [_build_profile(rec, idx) for idx, rec in enumerate(records)]
    candidate_pairs = _generate_candidate_pairs(profiles)

    eval_cache: dict[tuple[int, int], PairEvaluation] = {}
    auto_edges: list[tuple[int, int, PairEvaluation]] = []
    gray_edges: list[tuple[int, int, PairEvaluation]] = []
    vetoed_count = 0

    for i, j in sorted(candidate_pairs):
        ev = _evaluate_profiles(
            profiles[i],
            profiles[j],
            auto_merge_threshold=auto_merge_threshold,
            gray_zone_threshold=gray_zone_threshold,
        )
        eval_cache[(i, j)] = ev
        if ev.veto_reason is not None:
            vetoed_count += 1
        elif ev.decision == "auto_merge":
            auto_edges.append((i, j, ev))
        elif ev.decision == "gray_zone":
            gray_edges.append((i, j, ev))

    # Process exact persistent-ID matches first, then highest composite score deterministically
    auto_edges.sort(key=lambda item: (not item[2].is_exact_id, -item[2].score, item[0], item[1]))

    uf = _DiameterGuardedUnionFind(n, profiles=profiles)
    diameter_blocked: list[tuple[int, int, PairEvaluation, float]] = []
    for i, j, ev in auto_edges:
        merged, min_cross = uf.try_union(
            i,
            j,
            ev,
            profiles=profiles,
            eval_cache=eval_cache,
            diameter_threshold=diameter_threshold,
            auto_merge_threshold=auto_merge_threshold,
            gray_zone_threshold=gray_zone_threshold,
        )
        if not merged:
            diameter_blocked.append((i, j, ev, min_cross))

    clusters: list[DedupCluster] = []
    for root in sorted(uf.members.keys()):
        mems = tuple(uf.members[root])
        rules = uf.edge_rules[root]
        if rules:
            primary_rule = rules[0][0]
            min_sc = min(sc for _, sc in rules)
            max_sc = max(sc for _, sc in rules)
        else:
            primary_rule = "singleton"
            min_sc = 1.0
            max_sc = 1.0
        cluster_seed = "|".join(profiles[m].label for m in mems)
        cluster_id = f"clu-{hashlib.sha256(cluster_seed.encode('utf-8')).hexdigest()[:10]}"
        clusters.append(
            DedupCluster(
                cluster_id=cluster_id,
                canonical_index=mems[0],
                member_indices=mems,
                match_rule=primary_rule,
                min_score=round(min_sc, 4),
                max_score=round(max_sc, 4),
            )
        )

    # Emit gray-zone pairs only between distinct final clusters (deduplicated by cluster pair)
    seen_cluster_pairs: set[tuple[int, int]] = set()
    gray_zone_pairs: list[GrayZonePair] = []

    def _add_gray(i: int, j: int, score: float, rule: str, components: dict[str, float]) -> None:
        ri, rj = uf.find(i), uf.find(j)
        if ri == rj:
            return
        ckey = (ri, rj) if ri < rj else (rj, ri)
        if ckey in seen_cluster_pairs:
            return
        seen_cluster_pairs.add(ckey)
        pi, pj = profiles[i], profiles[j]
        gray_zone_pairs.append(
            GrayZonePair(
                left_index=i,
                right_index=j,
                left_label=pi.label,
                right_label=pj.label,
                left_title=pi.title_raw[:240],
                right_title=pj.title_raw[:240],
                score=round(score, 4),
                match_rule=rule,
                components=dict(components),
            )
        )

    for i, j, ev, min_cross in diameter_blocked:
        _add_gray(
            i,
            j,
            min_cross if min_cross > 0.0 else ev.score,
            "diameter_guard_blocked",
            ev.components,
        )
    for i, j, ev in gray_edges:
        _add_gray(i, j, ev.score, ev.match_rule, ev.components)

    duplicates_merged = n - len(clusters)
    return DedupRunResult(
        clusters=clusters,
        gray_zone_pairs=gray_zone_pairs,
        vetoed_count=vetoed_count,
        candidate_pairs_evaluated=len(candidate_pairs),
        duplicates_merged=duplicates_merged,
    )


def match_records_against_catalog(
    existing_records: Sequence[SourceRecord],
    incoming_records: Sequence[SourceRecord],
    *,
    auto_merge_threshold: float = DEFAULT_AUTO_MERGE_THRESHOLD,
    gray_zone_threshold: float = DEFAULT_GRAY_ZONE_THRESHOLD,
) -> tuple[dict[int, tuple[int, PairEvaluation]], list[GrayZonePair]]:
    """Match ``incoming_records`` against ``existing_records`` in O((M+N) log(M+N)).

    Returns:
        ``(matches, gray_zone_pairs)`` where ``matches`` maps
        ``incoming_idx -> (best_existing_idx, PairEvaluation)`` for ``auto_merge`` hits.
    """
    m = len(existing_records)
    n = len(incoming_records)
    if m == 0 or n == 0:
        return {}, []

    existing_profiles = [_build_profile(rec, idx) for idx, rec in enumerate(existing_records)]
    incoming_profiles = [_build_profile(rec, m + idx) for idx, rec in enumerate(incoming_records)]
    all_profiles = existing_profiles + incoming_profiles

    token_df: Counter[str] = Counter()
    for p in all_profiles:
        for tok in set(p.content_tokens):
            token_df[tok] += 1

    id_index: dict[tuple[Any, ...], list[int]] = defaultdict(list)
    fuzzy_index: dict[tuple[Any, ...], list[int]] = defaultdict(list)
    for p in existing_profiles:
        id_keys, fuzzy_keys = _block_keys_for_profile(p, token_df)
        for k in id_keys:
            id_index[k].append(p.index)
        for k in fuzzy_keys:
            fuzzy_index[k].append(p.index)

    matches: dict[int, tuple[int, PairEvaluation]] = {}
    gray_zone_pairs: list[GrayZonePair] = []

    for inc_pos, inc_prof in enumerate(incoming_profiles):
        id_keys, fuzzy_keys = _block_keys_for_profile(inc_prof, token_df)
        cand_existing: set[int] = set()
        for k in id_keys:
            cand_existing.update(id_index.get(k, ()))
        for k in fuzzy_keys:
            bucket = fuzzy_index.get(k, ())
            if len(bucket) <= _MAX_NON_ID_BUCKET_EXHAUSTIVE:
                cand_existing.update(bucket)
            else:
                cand_existing.update(bucket[:_MAX_NON_ID_BUCKET_EXHAUSTIVE])

        best_auto: tuple[int, PairEvaluation] | None = None
        best_gray: tuple[int, PairEvaluation] | None = None

        for ex_idx in sorted(cand_existing):
            ev = _evaluate_profiles(
                existing_profiles[ex_idx],
                inc_prof,
                auto_merge_threshold=auto_merge_threshold,
                gray_zone_threshold=gray_zone_threshold,
            )
            if ev.decision == "auto_merge":
                if best_auto is None or (ev.is_exact_id, ev.score) > (
                    best_auto[1].is_exact_id,
                    best_auto[1].score,
                ):
                    best_auto = (ex_idx, ev)
            elif ev.decision == "gray_zone":
                if best_gray is None or ev.score > best_gray[1].score:
                    best_gray = (ex_idx, ev)

        if best_auto is not None:
            matches[inc_pos] = best_auto
        elif best_gray is not None:
            ex_idx, ev = best_gray
            ex_prof = existing_profiles[ex_idx]
            gray_zone_pairs.append(
                GrayZonePair(
                    left_index=ex_idx,
                    right_index=inc_pos,
                    left_label=ex_prof.label,
                    right_label=inc_prof.label,
                    left_title=ex_prof.title_raw[:240],
                    right_title=inc_prof.title_raw[:240],
                    score=ev.score,
                    match_rule=ev.match_rule,
                    components=dict(ev.components),
                )
            )

    return matches, gray_zone_pairs


# ---------------------------------------------------------------------------
# Monotonic Richness Survivorship (ProviderRecord & SourceRecord)
# ---------------------------------------------------------------------------


def _author_list_richness(authors: Sequence[CslAuthor] | None) -> tuple[int, int]:
    if not authors:
        return (0, 0)
    char_sum = sum(
        len((a.family or "") + (a.given or "") + (a.literal or ""))
        for a in authors
    )
    return (len(authors), char_sum)


def _provider_richness_key(rec: ProviderRecord) -> tuple[int, int, int, int, int]:
    """Deterministic richness rank favoring VoR > preprint and authoritative providers."""
    vor_score = VOR_RANK.get(rec.vor_status, 0)
    if rec.is_preprint and vor_score == 0:
        vor_score = 1
    auth_score = PROVIDER_AUTHORITY_RANK.get(rec.provider, 1)
    has_doi = 1 if (rec.doi and clean_doi_for_schema(rec.doi)) else 0
    has_abs = 1 if (rec.abstract and len(rec.abstract.strip()) >= 20) else 0
    author_count = len(rec.authors)
    return (vor_score, has_doi, auth_score, has_abs, author_count)


def merge_provider_records_monotonic(records: Sequence[ProviderRecord]) -> ProviderRecord:
    """Merge a duplicate cluster of ``ProviderRecord``s via monotonic richness survivorship."""
    if not records:
        raise ValueError("Cannot merge an empty list of ProviderRecord objects.")
    if len(records) == 1:
        return records[0]

    # Pick richest base record (ties broken by earliest appearance for determinism)
    ordered = sorted(
        enumerate(records),
        key=lambda item: (_provider_richness_key(item[1]), -item[0]),
        reverse=True,
    )
    best = ordered[0][1]
    merged = ProviderRecord(
        provider=best.provider,
        title=best.title,
        year=best.year,
        authors=list(best.authors),
        venue=best.venue,
        csl_type=best.csl_type,
        volume=best.volume,
        issue=best.issue,
        page=best.page,
        doi=best.doi,
        isbn=best.isbn,
        url=best.url,
        language=best.language,
        abstract=best.abstract,
        openalex_id=best.openalex_id,
        pmid=best.pmid,
        pmcid=best.pmcid,
        arxiv_id=best.arxiv_id,
        oa_pdf_url=best.oa_pdf_url,
        content_license=best.content_license,
        jats_xml_available=best.jats_xml_available,
        jats_xml_url=best.jats_xml_url,
        is_preprint=best.is_preprint,
        vor_status=best.vor_status,
        vor_doi=best.vor_doi,
        preprint_dois=list(best.preprint_dois),
        peer_reviewed=best.peer_reviewed,
        retraction_status=best.retraction_status,
        retraction_reason=best.retraction_reason,
        referenced_dois=list(best.referenced_dois),
        referenced_openalex_ids=list(best.referenced_openalex_ids),
        cited_by_count=best.cited_by_count,
    )

    for _, sec in ordered[1:]:
        if not merged.doi and sec.doi:
            merged.doi = sec.doi
        if not merged.openalex_id and sec.openalex_id:
            merged.openalex_id = sec.openalex_id
        if not merged.pmid and sec.pmid:
            merged.pmid = sec.pmid
        if not merged.pmcid and sec.pmcid:
            merged.pmcid = sec.pmcid
        if sec.arxiv_id:
            if not merged.arxiv_id or _arxiv_version_num(sec.arxiv_id) > _arxiv_version_num(
                merged.arxiv_id
            ):
                merged.arxiv_id = sec.arxiv_id
        if not merged.isbn and sec.isbn:
            merged.isbn = sec.isbn
        if not merged.year and sec.year:
            merged.year = sec.year
        if _author_list_richness(sec.authors) > _author_list_richness(merged.authors):
            merged.authors = list(sec.authors)
        if not merged.venue and sec.venue:
            merged.venue = sec.venue
        if not merged.volume and sec.volume:
            merged.volume = sec.volume
        if not merged.issue and sec.issue:
            merged.issue = sec.issue
        if not merged.page and sec.page:
            merged.page = sec.page
        if not merged.url and sec.url:
            merged.url = sec.url
        if not merged.language and sec.language:
            merged.language = sec.language
        if sec.abstract and len(sec.abstract) > len(merged.abstract or ""):
            merged.abstract = sec.abstract
        if not merged.oa_pdf_url and sec.oa_pdf_url:
            merged.oa_pdf_url = sec.oa_pdf_url
        if not merged.content_license and sec.content_license:
            merged.content_license = sec.content_license
        if sec.jats_xml_available:
            merged.jats_xml_available = True
            merged.jats_xml_url = merged.jats_xml_url or sec.jats_xml_url
        if VOR_RANK.get(sec.vor_status, 0) > VOR_RANK.get(merged.vor_status, 0):
            merged.vor_status = sec.vor_status
            if sec.vor_status == "vor":
                merged.is_preprint = False
        if not merged.vor_doi and sec.vor_doi:
            merged.vor_doi = sec.vor_doi
            if merged.is_preprint and merged.vor_doi != merged.doi:
                merged.vor_status = "superseded_by_vor"
        for pdoi in sec.preprint_dois:
            if pdoi not in merged.preprint_dois:
                merged.preprint_dois.append(pdoi)
        if merged.peer_reviewed is None and sec.peer_reviewed is not None:
            merged.peer_reviewed = sec.peer_reviewed
        elif sec.peer_reviewed is True and merged.vor_status == "vor":
            merged.peer_reviewed = True
        if RETRACTION_RANK.get(sec.retraction_status, 0) > RETRACTION_RANK.get(
            merged.retraction_status, 0
        ):
            merged.retraction_status = sec.retraction_status
            merged.retraction_reason = sec.retraction_reason or merged.retraction_reason
        elif sec.retraction_reason and not merged.retraction_reason:
            merged.retraction_reason = sec.retraction_reason
        if sec.cited_by_count is not None and (
            merged.cited_by_count is None or sec.cited_by_count > merged.cited_by_count
        ):
            merged.cited_by_count = sec.cited_by_count
        for ref_doi in sec.referenced_dois:
            if ref_doi not in merged.referenced_dois:
                merged.referenced_dois.append(ref_doi)
        for ref_oa in sec.referenced_openalex_ids:
            if ref_oa not in merged.referenced_openalex_ids:
                merged.referenced_openalex_ids.append(ref_oa)

    return merged


def _is_source_retracted(rec: SourceRecord) -> bool:
    return (
        rec.evidence_tier == EvidenceTier.RETRACTED_BLOCKED
        or rec.lifecycle_status == "blocked_retracted"
        or rec.verification.retraction_status == "retracted"
        or rec.verification.status == VerificationStatus.RETRACTED_BLOCKED
    )


def merge_source_records_monotonic(
    existing: SourceRecord,
    incoming: SourceRecord,
    *,
    preserve_existing_identity: bool = True,
) -> SourceRecord:
    """Merge ``incoming`` into ``existing`` with strict monotonic richness & retraction safety.

    Guarantees (R23-021, R23-061):
    - NEVER downgrades ``RETRACTED_BLOCKED`` / ``retraction_status='retracted'``.
    - NEVER downgrades ``L1_FULLTEXT_SPAN`` or ``L2_ABSTRACT_ONLY`` to ``L3_METADATA_CITED``.
    - NEVER overwrites ``screened_out`` / ``full_text_parsed`` / ``synthesized`` / ``cited``.
    - Unions all external identifiers, tags, and ``sources_consulted`` monotonically.
    - Preserves ``existing.source_id`` and ``existing.citekey`` when ``preserve_existing_identity``.
    """
    merged = existing.model_copy(deep=True)
    if not preserve_existing_identity:
        ex_rank = EVIDENCE_TIER_RANK.get(existing.evidence_tier, 0)
        in_rank = EVIDENCE_TIER_RANK.get(incoming.evidence_tier, 0)
        if in_rank > ex_rank and not _is_source_retracted(existing):
            merged.source_id = incoming.source_id
            merged.citekey = incoming.citekey
            merged.csl.id = incoming.citekey

    # 1. Union external identifiers monotonically (never clobber existing valid IDs)
    ids = merged.identifiers
    inc_ids = incoming.identifiers
    if not ids.doi and inc_ids.doi:
        ids.doi = inc_ids.doi
    if not ids.openalex_id and inc_ids.openalex_id:
        ids.openalex_id = inc_ids.openalex_id
    if not ids.s2_paper_id and inc_ids.s2_paper_id:
        ids.s2_paper_id = inc_ids.s2_paper_id
    if not ids.pmid and inc_ids.pmid:
        ids.pmid = inc_ids.pmid
    if not ids.pmcid and inc_ids.pmcid:
        ids.pmcid = inc_ids.pmcid
    if inc_ids.arxiv_id:
        if not ids.arxiv_id or _arxiv_version_num(inc_ids.arxiv_id) > _arxiv_version_num(
            ids.arxiv_id
        ):
            ids.arxiv_id = inc_ids.arxiv_id
    if not ids.isbn and inc_ids.isbn:
        ids.isbn = inc_ids.isbn
    if not ids.trdizin_id and inc_ids.trdizin_id:
        ids.trdizin_id = inc_ids.trdizin_id
    if not ids.dergipark_oai_id and inc_ids.dergipark_oai_id:
        ids.dergipark_oai_id = inc_ids.dergipark_oai_id
    if not ids.yok_thesis_no and inc_ids.yok_thesis_no:
        ids.yok_thesis_no = inc_ids.yok_thesis_no
    if not ids.zotero_item_key and inc_ids.zotero_item_key:
        ids.zotero_item_key = inc_ids.zotero_item_key

    # 2. Enrich CSL bibliographic fields monotonically (preserve fuller authors & longest abstract)
    csl = merged.csl
    inc_csl = incoming.csl
    if _author_list_richness(inc_csl.author) > _author_list_richness(csl.author):
        csl.author = list(inc_csl.author or [])
    if csl.issued is None and inc_csl.issued is not None:
        csl.issued = inc_csl.issued.model_copy(deep=True)
    if not csl.container_title and inc_csl.container_title:
        csl.container_title = inc_csl.container_title
    if csl.volume is None and inc_csl.volume is not None:
        csl.volume = inc_csl.volume
    if csl.issue is None and inc_csl.issue is not None:
        csl.issue = inc_csl.issue
    if not csl.page and inc_csl.page:
        csl.page = inc_csl.page
    if not csl.DOI and (ids.doi or inc_csl.DOI):
        csl.DOI = ids.doi or inc_csl.DOI
    if not csl.ISBN and (ids.isbn or inc_csl.ISBN):
        csl.ISBN = ids.isbn or inc_csl.ISBN
    if not csl.URL and inc_csl.URL:
        csl.URL = inc_csl.URL
    if not csl.language and inc_csl.language:
        csl.language = inc_csl.language
    if inc_csl.abstract and len(inc_csl.abstract.strip()) > len((csl.abstract or "").strip()):
        csl.abstract = inc_csl.abstract

    # 3. Local files monotonicity (never lose verified PDF/JATS SHA-256!)
    files = merged.files
    inc_files = incoming.files
    if not files.local_pdf_path and inc_files.local_pdf_path:
        files.local_pdf_path = inc_files.local_pdf_path
    if not files.pdf_sha256 and inc_files.pdf_sha256:
        files.pdf_sha256 = inc_files.pdf_sha256
    if not files.jats_xml_path and inc_files.jats_xml_path:
        files.jats_xml_path = inc_files.jats_xml_path
    if not files.jats_sha256 and inc_files.jats_sha256:
        files.jats_sha256 = inc_files.jats_sha256
    if not files.oa_pdf_url and inc_files.oa_pdf_url:
        files.oa_pdf_url = inc_files.oa_pdf_url
    if not files.content_license and inc_files.content_license:
        files.content_license = inc_files.content_license
    _ingest_rank = {
        "jats_xml": 5,
        "oa_api": 4,
        "manual_hitl_upload": 4,
        "zotero_sync": 3,
        "abstract_only": 2,
        "metadata_only": 1,
    }
    if _ingest_rank.get(inc_files.ingest_method, 0) > _ingest_rank.get(files.ingest_method, 0):
        files.ingest_method = inc_files.ingest_method

    # 4. Verification, VoR, and Retraction monotonicity (fail-closed!)
    ver = merged.verification
    inc_ver = incoming.verification
    for src_auth in inc_ver.sources_consulted:
        if src_auth not in ver.sources_consulted:
            ver.sources_consulted.append(src_auth)
    for issue in inc_ver.issues:
        if issue not in ver.issues:
            ver.issues.append(issue)
    if VOR_RANK.get(inc_ver.vor_status, 0) > VOR_RANK.get(ver.vor_status, 0):
        ver.vor_status = inc_ver.vor_status
    if not ver.superseded_by_doi and inc_ver.superseded_by_doi:
        ver.superseded_by_doi = inc_ver.superseded_by_doi
    if ver.peer_reviewed is None and inc_ver.peer_reviewed is not None:
        ver.peer_reviewed = inc_ver.peer_reviewed
    if ver.reconciliation_score is None and inc_ver.reconciliation_score is not None:
        ver.reconciliation_score = inc_ver.reconciliation_score

    if RETRACTION_RANK.get(inc_ver.retraction_status, 0) > RETRACTION_RANK.get(
        ver.retraction_status, 0
    ):
        ver.retraction_status = inc_ver.retraction_status
    if not ver.retraction_reason and inc_ver.retraction_reason:
        ver.retraction_reason = inc_ver.retraction_reason
    if not ver.retraction_doi and inc_ver.retraction_doi:
        ver.retraction_doi = inc_ver.retraction_doi
    if not ver.retraction_date and inc_ver.retraction_date:
        ver.retraction_date = inc_ver.retraction_date
    if not ver.retraction_source and inc_ver.retraction_source:
        ver.retraction_source = inc_ver.retraction_source

    any_retracted = _is_source_retracted(existing) or _is_source_retracted(incoming)
    if any_retracted:
        ver.retraction_status = "retracted"
        allow_subj = existing.verification.allow_retracted_as_subject or (
            incoming.verification.allow_retracted_as_subject
            and _is_source_retracted(incoming)
        )
        ver.allow_retracted_as_subject = allow_subj
        if not allow_subj:
            merged.evidence_tier = EvidenceTier.RETRACTED_BLOCKED
            merged.lifecycle_status = "blocked_retracted"
            ver.status = VerificationStatus.RETRACTED_BLOCKED
    else:
        # Preserve higher evidence tier monotonically (L1 > L2 > L3 > UNVERIFIED_BLOCKED)
        if EVIDENCE_TIER_RANK.get(incoming.evidence_tier, 0) > EVIDENCE_TIER_RANK.get(
            merged.evidence_tier, 0
        ):
            merged.evidence_tier = incoming.evidence_tier
        # Preserve higher verification status monotonically
        if VERIFICATION_RANK.get(inc_ver.status, 0) > VERIFICATION_RANK.get(ver.status, 0):
            ver.status = inc_ver.status
        # Preserve screened_out explicitly; otherwise keep higher lifecycle rank
        if existing.lifecycle_status == "screened_out":
            merged.lifecycle_status = "screened_out"
        elif LIFECYCLE_RANK.get(incoming.lifecycle_status, 0) > LIFECYCLE_RANK.get(
            merged.lifecycle_status, 0
        ):
            merged.lifecycle_status = incoming.lifecycle_status

    # 5. Preserve attestation (upgrading awaiting-PDF attestation on L3->L1) & union tags
    if merged.user_attestation is None and incoming.user_attestation is not None:
        merged.user_attestation = incoming.user_attestation.model_copy(deep=True)
    elif (
        merged.evidence_tier == EvidenceTier.L1_FULLTEXT_SPAN
        and merged.user_attestation is not None
        and merged.user_attestation.reason == "yok_thesis_awaiting_pdf"
        and incoming.user_attestation is not None
        and incoming.user_attestation.reason != "yok_thesis_awaiting_pdf"
    ):
        merged.user_attestation = incoming.user_attestation.model_copy(deep=True)
    for tag in incoming.tags:
        if tag not in merged.tags:
            merged.tags.append(tag)

    return merged


# ---------------------------------------------------------------------------
# Audited Dedup Ledger (sources/dedup_log.jsonl) & Gray-Zone Review Packet
# ---------------------------------------------------------------------------


def make_dedup_log_entry(
    *,
    operation: Literal["search", "snowball", "import", "catalog_dedup"],
    cluster_id: str,
    decision: Literal["auto_merge", "gray_zone"],
    canonical_source_id: str,
    duplicate_source_ids: Sequence[str],
    match_rule: str,
    score: float,
    providers: Sequence[str] = (),
    adjudicated_by: str = "deterministic_asysd",
) -> dict[str, Any]:
    """Create a schema-v2.0.0 audited deduplication ledger record."""
    stamp = datetime.now(UTC).strftime("%Y%m%d%H%M%S")
    return {
        "schema_version": SCHEMA_VERSION,
        "dedup_id": f"ddp-{stamp}-{secrets.token_hex(4)}",
        "timestamp": utc_now_iso(),
        "operation": operation,
        "cluster_id": cluster_id,
        "decision": decision,
        "canonical_source_id": canonical_source_id,
        "duplicate_source_ids": list(duplicate_source_ids),
        "match_rule": match_rule,
        "score": round(float(score), 4),
        "adjudicated_by": adjudicated_by,
        "providers": list(providers),
    }


def append_dedup_log(ws: Workspace, entries: Sequence[dict[str, Any]]) -> int:
    """Append audited deduplication entries to ``sources/dedup_log.jsonl`` under file lock."""
    if not entries:
        return 0
    target = ws.sources_dir / "dedup_log.jsonl"
    target.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        json.dumps(entry, ensure_ascii=False, separators=(",", ":"))
        for entry in entries
    ]
    payload = "\n".join(lines) + "\n"
    with workspace_file_lock(target):
        with target.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
    return len(entries)


def write_gray_zone_packet(
    ws: Workspace,
    pairs: Sequence[GrayZonePair],
    *,
    operation: str,
) -> Path | None:
    """Write a SHA-256 tamper-sealed gray-zone review packet under ``.research/dedup/``."""
    if not pairs:
        return None
    stamp = datetime.now(UTC).strftime("%Y%m%d%H%M%S")
    batch_id = f"dedup-{stamp}-{secrets.token_hex(4)}"
    items = [
        {
            "pair_id": f"gz-{idx + 1:03d}",
            "left_label": redact_secrets(p.left_label),
            "right_label": redact_secrets(p.right_label),
            "left_title": redact_secrets(p.left_title),
            "right_title": redact_secrets(p.right_title),
            "score": p.score,
            "match_rule": p.match_rule,
            "components": p.components,
        }
        for idx, p in enumerate(pairs)
    ]
    seal_body = json.dumps(
        {
            "schema_version": SCHEMA_VERSION,
            "batch_id": batch_id,
            "operation": operation,
            "items": items,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    packet_sha256 = hashlib.sha256(seal_body.encode("utf-8")).hexdigest()
    packet = {
        "schema_version": SCHEMA_VERSION,
        "batch_id": batch_id,
        "created_at": utc_now_iso(),
        "operation": operation,
        "packet_sha256": packet_sha256,
        "items": items,
    }
    dest = ws.research_dir / "dedup" / f"{batch_id}.json"
    write_text_utf8(
        dest,
        json.dumps(packet, ensure_ascii=False, indent=2) + "\n",
        atomic=True,
    )
    return dest
