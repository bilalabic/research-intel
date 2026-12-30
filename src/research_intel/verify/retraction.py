"""Offline Retraction Watch CSV cache loader, updater, and multi-source retraction cross-check.

Implements ADR-009 & ADR-010 (EXT-06):
- Uses Crossref's open Retraction Watch CSV (``gitlab.com/crossref/retraction-watch-data``)
  with explicit attribution to Crossref and Retraction Watch / Center for Scientific Integrity.
- Cross-checks offline CSV against live Crossref ``update-to``/``updated-by`` and OpenAlex
  ``is_retracted`` signals (fail-closed precedence: retracted > expression_of_concern > corrected).
"""

from __future__ import annotations

import csv
import difflib
import io
import json
import os
import re
import tempfile
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

from research_intel.core.io_utils import (
    atomic_replace,
    read_text_utf8,
    sha256_file,
    write_json,
    write_text_utf8,
)
from research_intel.core.provenance import record_event
from research_intel.core.text import norm_words
from research_intel.core.workspace import Workspace
from research_intel.discovery.http_client import (
    AcademicHttpClient,
    ProviderRecord,
    canonical_cache_url,
    clean_doi_for_schema,
)
from research_intel.schemas.catalog import AuthoritySource, RetractionStatus
from research_intel.schemas.common import utc_now_iso
from research_intel.verify.hijacked_journals import (
    HijackedJournalIndex,
    HijackedJournalMatch,
    default_hijacked_journal_index,
)

RETRACTION_WATCH_CSV_URL = (
    "https://gitlab.com/crossref/retraction-watch-data/-/raw/main/retraction_watch.csv"
)
RETRACTION_WATCH_ATTRIBUTION = (
    "Retraction Watch Database via Crossref "
    "(https://gitlab.com/crossref/retraction-watch-data); "
    "attribution: Crossref and Retraction Watch / Center for Scientific Integrity."
)
RETRACTION_CACHE_FILENAME = "retraction_watch.csv"
RETRACTION_ETAG_FILENAME = "retraction_watch.csv.etag"
RETRACTION_WATCH_MAX_BYTES: int = 250 * 1024 * 1024  # 250 MiB streaming cap

_INVALID_DOI_MARKERS: frozenset[str] = frozenset(
    {"", "0", "-", "unavailable", "n/a", "na", "none", "null"}
)
_EMBEDDED_DOI_RE = re.compile(r"\b(10\.[0-9]{4,9}/[^\s,;]+)")
_ISO_DATE_RE = re.compile(r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})")
_US_DATE_RE = re.compile(r"^(\d{1,2})/(\d{1,2})/(\d{4})")
_YEAR_ONLY_RE = re.compile(r"\b(1[89]\d{2}|20\d{2})\b")

_GENERIC_TITLE_EXACT: frozenset[str] = frozenset(
    {
        "editorial",
        "comment",
        "comments",
        "commentary",
        "reply",
        "response",
        "letter",
        "letter to the editor",
        "corrigendum",
        "erratum",
        "retraction",
        "retraction notice",
        "retraction note",
        "expression of concern",
        "book review",
        "introduction",
        "preface",
        "foreword",
        "abstract",
        "abstracts",
        "acknowledgment",
        "acknowledgement",
        "discussion",
        "author reply",
        "authors reply",
        "publisher correction",
        "author correction",
        "note",
        "announcement",
        "obituary",
    }
)
_GENERIC_TITLE_PREFIXES: tuple[str, ...] = (
    "comment on ",
    "comments on ",
    "reply to ",
    "response to ",
    "retraction notice",
    "retraction note",
    "retraction of ",
    "retracted ",
    "corrigendum to ",
    "erratum to ",
    "correction to ",
    "expression of concern",
    "letter regarding ",
    "book review ",
)

_MIN_FUZZY_TITLE_CHARS = 24
_MIN_FUZZY_TITLE_TOKENS = 4
_MIN_LENGTH_RATIO = 0.65
_FUZZY_TITLE_THRESHOLD = 0.94


@dataclass
class RetractionRecord:
    """Single parsed row from the Retraction Watch CSV dataset."""

    record_id: str
    title: str
    original_paper_doi: str | None
    retraction_doi: str | None
    retraction_nature: str
    reason: str
    retraction_date: str | None
    status: RetractionStatus
    reinstated: bool = False
    author: str = ""
    original_paper_year: int | None = None


@dataclass
class RetractionCheckResult:
    """Merged multi-source retraction verification outcome."""

    status: RetractionStatus = "unchecked"
    reason: str | None = None
    retraction_doi: str | None = None
    retraction_date: str | None = None
    retraction_source: str | None = None
    matched_record: RetractionRecord | None = None
    sources_consulted: list[AuthoritySource] = field(default_factory=list)
    signals: list[str] = field(default_factory=list)
    reinstated: bool = False
    hijacked_matches: list[HijackedJournalMatch] = field(default_factory=list)


@dataclass
class RetractionSyncResult:
    """Summary of syncing/importing the offline Retraction Watch CSV cache."""

    cache_path: Path
    record_count: int
    doi_index_count: int
    source_origin: str
    attribution: str = RETRACTION_WATCH_ATTRIBUTION
    synced_at: str = field(default_factory=utc_now_iso)
    provenance_event_id: str | None = None
    etag: str | None = None
    not_modified: bool = False


def _is_reinstatement_nature(nature: str) -> bool:
    return "reinstat" in (nature or "").strip().lower()


def _classify_nature(nature: str) -> RetractionStatus:
    lowered = (nature or "").strip().lower()
    if "reinstat" in lowered:
        return "clean"
    if "retract" in lowered or "withdraw" in lowered:
        return "retracted"
    if "concern" in lowered:
        return "expression_of_concern"
    if any(tok in lowered for tok in ("correct", "errat", "corrigend")):
        return "corrected_notice"
    return "retracted" if lowered else "unchecked"


def _parse_rw_date(raw: str | None) -> tuple[int, int, int] | None:
    """Parse Retraction Watch dates (``M/D/YYYY H:MM``, ``YYYY-MM-DD``, ``YYYY``) into YMD tuple."""
    if not raw:
        return None
    token = raw.strip().split()[0] if raw.strip() else ""
    if not token:
        return None
    m_iso = _ISO_DATE_RE.match(token)
    if m_iso:
        y, m, d = int(m_iso.group(1)), int(m_iso.group(2)), int(m_iso.group(3))
        if 1800 <= y <= 2100 and 1 <= m <= 12 and 1 <= d <= 31:
            return (y, m, d)
    m_us = _US_DATE_RE.match(token)
    if m_us:
        m, d, y = int(m_us.group(1)), int(m_us.group(2)), int(m_us.group(3))
        if 1800 <= y <= 2100 and 1 <= m <= 12 and 1 <= d <= 31:
            return (y, m, d)
    m_yr = _YEAR_ONLY_RE.search(token)
    if m_yr:
        return (int(m_yr.group(1)), 1, 1)
    return None


def _parse_year(raw: str | None) -> int | None:
    parsed = _parse_rw_date(raw)
    return parsed[0] if parsed is not None else None


def _clean_csv_doi(raw: str | None) -> str | None:
    if not raw:
        return None
    stripped = raw.strip()
    if stripped.lower() in _INVALID_DOI_MARKERS:
        return None
    return clean_doi_for_schema(stripped)


def _is_generic_title(norm_title: str) -> bool:
    if not norm_title:
        return True
    if norm_title in _GENERIC_TITLE_EXACT:
        return True
    return any(norm_title.startswith(pref) for pref in _GENERIC_TITLE_PREFIXES)


def _get_col(row: dict[str, str], *candidates: str) -> str:
    for key in candidates:
        if key in row and row[key] is not None:
            return row[key].strip()
    lowered = {k.strip().lower(): (v or "").strip() for k, v in row.items() if k}
    for key in candidates:
        val = lowered.get(key.lower())
        if val:
            return val
    return ""


def _status_rank(status: RetractionStatus) -> int:
    ranks: dict[RetractionStatus, int] = {
        "unchecked": 0,
        "clean": 1,
        "corrected_notice": 2,
        "expression_of_concern": 3,
        "retracted": 4,
    }
    return ranks.get(status, 0)


def _resolve_rw_records(records: Sequence[RetractionRecord]) -> RetractionRecord:
    """Resolve multiple RW rows for the same work chronologically by ``RetractionDate``.

    A newer ``Reinstatement`` clears an earlier ``Retraction`` / ``Expression of concern``.
    A later minor ``Correction`` never clears an active ``Retraction``.
    Same-day ties or undated rows fail closed by strictest ``_status_rank``.
    """
    if len(records) == 1:
        return records[0]

    dated: list[tuple[tuple[int, int, int], int, RetractionRecord]] = []
    undated: list[RetractionRecord] = []
    for rec in records:
        parsed_date = _parse_rw_date(rec.retraction_date)
        if parsed_date is not None:
            # On the same date, process Reinstatement (0) before Retraction (4) so ties fail closed.
            is_reinst_tie = rec.reinstated or _is_reinstatement_nature(rec.retraction_nature)
            tie_prio = 0 if is_reinst_tie else _status_rank(rec.status)
            dated.append((parsed_date, tie_prio, rec))
        else:
            undated.append(rec)

    active: RetractionRecord | None = None
    if dated:
        dated.sort(key=lambda item: (item[0], item[1]))
        for _, _, rec in dated:
            is_reinst = rec.reinstated or _is_reinstatement_nature(rec.retraction_nature)
            if is_reinst:
                active = rec
            elif (
                active is None
                or active.reinstated
                or _is_reinstatement_nature(active.retraction_nature)
                or _status_rank(rec.status) >= _status_rank(active.status)
            ):
                active = rec

    if undated:
        best_undated = max(undated, key=lambda r: _status_rank(r.status))
        if active is None:
            active = best_undated
        elif not (active.reinstated or _is_reinstatement_nature(active.retraction_nature)):
            if _status_rank(best_undated.status) > _status_rank(active.status):
                active = best_undated

    if active is None:
        raise RuntimeError("_resolve_rw_records requires at least one RetractionRecord.")
    return active


def _author_compatible(query_author: str | None, rw_author: str) -> bool:
    if not query_author or not rw_author:
        return True
    q_tokens = norm_words(query_author).split()
    rw_tokens = set(norm_words(rw_author).split())
    if not q_tokens or not rw_tokens:
        return True
    # Match surname (first or last token depending on "Surname, Given" vs "Given Surname")
    if "," in query_author:
        surname_toks = norm_words(query_author.split(",", 1)[0]).split()
        if surname_toks and surname_toks[-1] in rw_tokens:
            return True
    return q_tokens[-1] in rw_tokens or q_tokens[0] in rw_tokens


class RetractionWatchIndex:
    """In-memory indexed Retraction Watch lookup with DOI veto & rare-token blocking."""

    def __init__(self, records: Sequence[RetractionRecord] = ()) -> None:
        self.records: list[RetractionRecord] = list(records)
        self._by_doi_rows: dict[str, list[RetractionRecord]] = {}
        self._by_doi: dict[str, RetractionRecord] = {}
        self._by_title: dict[str, list[RetractionRecord]] = {}

        for rec in self.records:
            clean_doi = _clean_csv_doi(rec.original_paper_doi)
            if clean_doi:
                self._by_doi_rows.setdefault(clean_doi, []).append(rec)
            norm_t = norm_words(rec.title)
            if norm_t:
                self._by_title.setdefault(norm_t, []).append(rec)

        for doi_key, bucket in self._by_doi_rows.items():
            self._by_doi[doi_key] = _resolve_rw_records(bucket)

        # Build top-3 rare-token (len >= 4) inverted blocking index over descriptive titles
        token_df: Counter[str] = Counter()
        title_long_tokens: dict[str, list[str]] = {}
        for norm_t in self._by_title:
            if len(norm_t) < _MIN_FUZZY_TITLE_CHARS or _is_generic_title(norm_t):
                continue
            words = norm_t.split()
            if len(words) < _MIN_FUZZY_TITLE_TOKENS:
                continue
            long_toks = list(dict.fromkeys(w for w in words if len(w) >= 4))
            if not long_toks:
                continue
            title_long_tokens[norm_t] = long_toks
            token_df.update(long_toks)

        self._token_df = token_df
        self._rare_token_index: dict[str, list[str]] = {}
        for norm_t, long_toks in title_long_tokens.items():
            top3_rare = sorted(long_toks, key=lambda t: (token_df[t], -len(t), t))[:3]
            for tok in top3_rare:
                self._rare_token_index.setdefault(tok, []).append(norm_t)

    @property
    def record_count(self) -> int:
        return len(self.records)

    @property
    def doi_count(self) -> int:
        return len(self._by_doi)

    def _filter_compatible(
        self,
        bucket: Sequence[RetractionRecord],
        *,
        norm_doi: str | None,
        year: int | None,
        author: str | None,
    ) -> list[RetractionRecord]:
        out: list[RetractionRecord] = []
        for rec in bucket:
            rec_doi = _clean_csv_doi(rec.original_paper_doi)
            # Hard DOI-mismatch veto: distinct valid DOIs can NEVER match via title fallback
            if norm_doi and rec_doi and rec_doi != norm_doi:
                continue
            if (
                year is not None
                and rec.original_paper_year is not None
                and abs(rec.original_paper_year - year) > 1
            ):
                continue
            if not _author_compatible(author, rec.author):
                continue
            out.append(rec)
        return out

    def lookup(
        self,
        *,
        doi: str | None = None,
        title: str | None = None,
        year: int | None = None,
        author: str | None = None,
    ) -> RetractionRecord | None:
        """Look up a paper by exact DOI or guarded rare-token title blocking."""
        norm_doi = _clean_csv_doi(doi)
        if norm_doi and norm_doi in self._by_doi:
            return self._by_doi[norm_doi]

        norm_title = norm_words(title)
        if not norm_title or _is_generic_title(norm_title):
            return None

        title_tokens = norm_title.split()
        # Exact title fallback (DOI absent or DOI-less RW row with descriptive title)
        exact = self._by_title.get(norm_title)
        if exact:
            if norm_doi is None or (
                len(norm_title) >= _MIN_FUZZY_TITLE_CHARS
                and len(title_tokens) >= _MIN_FUZZY_TITLE_TOKENS
            ):
                compat = self._filter_compatible(
                    exact,
                    norm_doi=norm_doi,
                    year=year,
                    author=author,
                )
                if compat:
                    return _resolve_rw_records(compat)

        # Skip fuzzy scan completely when a valid DOI was already checked (O(1) speed + zero FP)
        if norm_doi is not None:
            return None

        if len(norm_title) < _MIN_FUZZY_TITLE_CHARS or len(title_tokens) < _MIN_FUZZY_TITLE_TOKENS:
            return None

        query_long_tokens = [t for t in dict.fromkeys(title_tokens) if len(t) >= 4]
        if not query_long_tokens:
            return None

        candidates: set[str] = set()
        for tok in query_long_tokens:
            posting = self._rare_token_index.get(tok)
            if posting:
                candidates.update(posting)
        if not candidates:
            return None

        max_len_diff = max(12, int(len(norm_title) * 0.2))
        best_rec: RetractionRecord | None = None
        best_score = 0.0
        for candidate_title in candidates:
            len_a = len(norm_title)
            len_b = len(candidate_title)
            if abs(len_b - len_a) > max_len_diff:
                continue
            if min(len_a, len_b) / max(len_a, len_b) < _MIN_LENGTH_RATIO:
                continue
            matcher = difflib.SequenceMatcher(None, norm_title, candidate_title)
            if matcher.quick_ratio() < _FUZZY_TITLE_THRESHOLD:
                continue
            score = matcher.ratio()
            if score >= _FUZZY_TITLE_THRESHOLD and score > best_score:
                compat = self._filter_compatible(
                    self._by_title[candidate_title],
                    norm_doi=None,
                    year=year,
                    author=author,
                )
                if compat:
                    best_score = score
                    best_rec = _resolve_rw_records(compat)
        return best_rec


def _parse_retraction_watch_reader(reader: csv.DictReader[str]) -> RetractionWatchIndex:
    if not reader.fieldnames:
        raise ValueError("Retraction Watch CSV is empty or missing a header row.")

    normalized_headers = {f.strip().lower() for f in reader.fieldnames if f and f.strip()}
    has_title = "title" in normalized_headers
    has_doi = bool(normalized_headers & {"originalpaperdoi", "original_paper_doi", "doi"})
    has_nature_or_reason = bool(
        normalized_headers & {"retractionnature", "retraction_nature", "nature", "reason"}
    )
    if not (has_title and has_doi and has_nature_or_reason):
        raise ValueError(
            "Invalid Retraction Watch CSV: missing required headers "
            "(expected Title, OriginalPaperDOI, and RetractionNature/Reason)."
        )

    records: list[RetractionRecord] = []
    for idx, row in enumerate(reader, start=1):
        if not isinstance(row, dict):
            continue
        title = _get_col(row, "Title", "title")
        orig_doi = _clean_csv_doi(_get_col(row, "OriginalPaperDOI", "original_paper_doi", "DOI"))
        if not title and not orig_doi:
            continue
        nature = _get_col(row, "RetractionNature", "retraction_nature", "Nature") or "Retraction"
        reason = _get_col(row, "Reason", "reason")
        retraction_doi = _clean_csv_doi(_get_col(row, "RetractionDOI", "retraction_doi"))
        retraction_date = _get_col(row, "RetractionDate", "retraction_date") or None
        record_id = _get_col(row, "Record ID", "RecordID", "record_id") or str(idx)
        author = _get_col(row, "Author", "author")
        orig_year = _parse_year(_get_col(row, "OriginalPaperDate", "original_paper_date"))
        records.append(
            RetractionRecord(
                record_id=record_id,
                title=title,
                original_paper_doi=orig_doi,
                retraction_doi=retraction_doi,
                retraction_nature=nature,
                reason=reason,
                retraction_date=retraction_date,
                status=_classify_nature(nature),
                reinstated=_is_reinstatement_nature(nature),
                author=author,
                original_paper_year=orig_year,
            )
        )
    if not records:
        raise ValueError(
            "Invalid Retraction Watch CSV: parsed zero valid retraction records."
        )
    return RetractionWatchIndex(records)


def parse_retraction_watch_csv(csv_text: str) -> RetractionWatchIndex:
    """Parse Retraction Watch CSV text into a ``RetractionWatchIndex``."""
    cleaned = csv_text.lstrip("\ufeff")
    reader = csv.DictReader(io.StringIO(cleaned))
    return _parse_retraction_watch_reader(reader)


def parse_retraction_watch_csv_file(path: Path | str) -> RetractionWatchIndex:
    """Stream-parse a Retraction Watch CSV file from disk without loading duplicate copies."""
    with Path(path).open("r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        return _parse_retraction_watch_reader(reader)


def default_retraction_cache_path(ws: Workspace) -> Path:
    return ws.cache_dir / RETRACTION_CACHE_FILENAME


def default_retraction_etag_path(ws: Workspace) -> Path:
    return ws.cache_dir / RETRACTION_ETAG_FILENAME


def _read_cached_etag(etag_path: Path, url: str) -> str | None:
    if not etag_path.is_file():
        return None
    try:
        raw = read_text_utf8(etag_path).strip()
    except OSError:
        return None
    if not raw:
        return None
    if raw.startswith("{"):
        try:
            data = json.loads(raw)
        except ValueError:
            return None
        if isinstance(data, dict):
            stored_url = data.get("url")
            if stored_url and stored_url != canonical_cache_url(url):
                return None
            val = data.get("etag")
            return str(val).strip() if val else None
        return None
    return raw


def _write_cached_etag(etag_path: Path, url: str, etag: str | None) -> None:
    if etag and etag.strip():
        write_json(
            etag_path,
            {
                "url": canonical_cache_url(url),
                "etag": etag.strip(),
                "updated_at": utc_now_iso(),
            },
        )
    else:
        etag_path.unlink(missing_ok=True)


def _stream_copy_file(src: Path, dst: Path) -> None:
    if src.resolve() == dst.resolve():
        return
    dst.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".ri_rw_", dir=str(dst.parent))
    tmp_path = Path(tmp_name)
    try:
        with src.open("rb") as in_fh, os.fdopen(fd, "wb") as out_fh:
            while chunk := in_fh.read(65536):
                out_fh.write(chunk)
        atomic_replace(tmp_path, dst)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def load_retraction_watch_cache(ws: Workspace | None) -> RetractionWatchIndex | None:
    """Load ``.research/cache/retraction_watch.csv`` if present; returns ``None`` if absent."""
    if ws is None:
        return None
    cache_path = default_retraction_cache_path(ws)
    if not cache_path.is_file():
        return None
    return parse_retraction_watch_csv_file(cache_path)


def sync_retraction_watch(
    ws: Workspace,
    *,
    csv_path: Path | str | None = None,
    url: str = RETRACTION_WATCH_CSV_URL,
    http: AcademicHttpClient | None = None,
    max_bytes: int = RETRACTION_WATCH_MAX_BYTES,
) -> RetractionSyncResult:
    """Update ``.research/cache/retraction_watch.csv`` from a local CSV file or Crossref GitLab.

    Always downloads into a sibling staging file and validates required Retraction Watch CSV
    headers and non-empty rows BEFORE atomic replacement so HTML error pages never wipe cache.
    """
    target = default_retraction_cache_path(ws)
    etag_path = default_retraction_etag_path(ws)
    new_etag: str | None = None
    not_modified = False

    if csv_path is not None:
        src = Path(csv_path)
        if not src.is_file():
            raise FileNotFoundError(f"Retraction Watch CSV file not found: {src}")
        index = parse_retraction_watch_csv_file(src)
        _stream_copy_file(src, target)
        etag_path.unlink(missing_ok=True)
        origin = f"local:{src.name}"
    else:
        own_http = http is None
        client = http or AcademicHttpClient(cache_dir=ws.cache_dir)
        cached_etag = _read_cached_etag(etag_path, url) if target.is_file() else None
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, stage_name = tempfile.mkstemp(prefix=".ri_rw_stage_", dir=str(target.parent))
        os.close(fd)
        stage_path = Path(stage_name)
        try:
            if hasattr(client, "download_to_file"):
                _, new_etag, not_modified = client.download_to_file(
                    url,
                    stage_path,
                    max_bytes=max_bytes,
                    etag=cached_etag,
                    provider="retraction_watch_offline",
                )
            else:
                res = client.get_text(url, use_cache=False, provider="retraction_watch_offline")
                if not res.ok or not isinstance(res.payload, str):
                    raise RuntimeError(
                        "Failed to download Retraction Watch CSV: "
                        f"{res.error_message or res.status_code}"
                    )
                write_text_utf8(stage_path, res.payload)
                new_etag = res.headers.get("etag") if isinstance(res.headers, dict) else None

            if not_modified:
                stage_path.unlink(missing_ok=True)
                if not target.is_file():
                    raise ValueError(
                        "Received HTTP 304 Not Modified for Retraction Watch CSV but no local "
                        "cache exists."
                    )
                index = parse_retraction_watch_csv_file(target)
            else:
                # Validate CSV headers & non-empty rows in staging BEFORE replacing target!
                index = parse_retraction_watch_csv_file(stage_path)
                atomic_replace(stage_path, target)

            _write_cached_etag(etag_path, url, new_etag)
            origin = url
        except BaseException:
            stage_path.unlink(missing_ok=True)
            raise
        finally:
            if own_http:
                client.close()

    synced_at = utc_now_iso()
    try:
        state = ws.load_state()
        state.last_retraction_sync_at = synced_at
        state.updated_at = synced_at
        ws.save_state(state)
    except (FileNotFoundError, ValueError):
        pass

    ev = record_event(
        ws,
        activity_type="retraction_sync",
        tool_name="ri verify retractions",
        output_sha256=sha256_file(target),
        llm_involved=False,
        disclosure_category="none",
        human_verified=False,
        summary_note=(
            f"Synced offline Retraction Watch CSV ({index.record_count} records, "
            f"{index.doi_count} DOIs, not_modified={not_modified}). "
            f"{RETRACTION_WATCH_ATTRIBUTION}"
        )[:480],
    )
    return RetractionSyncResult(
        cache_path=target,
        record_count=index.record_count,
        doi_index_count=index.doi_count,
        source_origin=origin,
        attribution=RETRACTION_WATCH_ATTRIBUTION,
        synced_at=synced_at,
        provenance_event_id=ev.prov_id,
        etag=new_etag,
        not_modified=not_modified,
    )


def check_retraction(
    *,
    doi: str | None = None,
    title: str | None = None,
    vor_doi: str | None = None,
    year: int | None = None,
    author: str | None = None,
    rw_index: RetractionWatchIndex | None = None,
    provider_records: Sequence[ProviderRecord] = (),
    urls: Sequence[str] = (),
    hijacked_index: HijackedJournalIndex | None = None,
) -> RetractionCheckResult:
    """Cross-check Retraction Watch CSV, Crossref, OpenAlex, EPMC, and hijacked domains."""
    status: RetractionStatus = "unchecked"
    reasons: list[str] = []
    signals: list[str] = []
    sources_consulted: list[AuthoritySource] = []
    matched_record: RetractionRecord | None = None
    retraction_doi: str | None = None
    retraction_date: str | None = None
    retraction_source: str | None = None
    reinstated = False

    if rw_index is not None:
        sources_consulted.append("retraction_watch_offline")
        rw_match = rw_index.lookup(doi=doi, title=title, year=year, author=author)
        if (
            rw_match is None
            and vor_doi
            and clean_doi_for_schema(vor_doi) != clean_doi_for_schema(doi)
        ):
            rw_match = rw_index.lookup(doi=vor_doi, title=None, year=year, author=author)
        if rw_match is not None:
            matched_record = rw_match
            retraction_doi = rw_match.retraction_doi
            retraction_date = rw_match.retraction_date
            reinstated = bool(rw_match.reinstated)
            if _status_rank(rw_match.status) > _status_rank(status):
                status = rw_match.status
            if rw_match.status in ("retracted", "expression_of_concern", "corrected_notice"):
                retraction_source = "retraction_watch_offline"
            detail = (
                f"Retraction Watch ({rw_match.retraction_nature}): "
                f"{rw_match.reason or 'unspecified reason'}"
            )
            reasons.append(detail)
            signals.append(detail)
        elif status == "unchecked":
            status = "clean"

    candidate_urls: list[str] = [u for u in urls if isinstance(u, str) and u.strip()]
    for rec in provider_records:
        if rec.provider not in sources_consulted:
            sources_consulted.append(rec.provider)
        for u in (rec.url, rec.landing_page_url, rec.oa_pdf_url):
            if isinstance(u, str) and u.strip():
                candidate_urls.append(u.strip())
        if rec.retraction_status != "unchecked":
            prev_rank = _status_rank(status)
            new_rank = _status_rank(rec.retraction_status)
            if new_rank > prev_rank:
                status = rec.retraction_status
                if rec.retraction_status == "retracted":
                    reinstated = False
            if rec.retraction_status in ("retracted", "expression_of_concern", "corrected_notice"):
                if retraction_source is None or new_rank > prev_rank:
                    retraction_source = rec.provider
                if retraction_doi is None and rec.retraction_reason:
                    m_doi = _EMBEDDED_DOI_RE.search(rec.retraction_reason)
                    if m_doi:
                        retraction_doi = clean_doi_for_schema(m_doi.group(1))
                detail = rec.retraction_reason or f"{rec.provider}: {rec.retraction_status}"
                reasons.append(detail)
                signals.append(detail)

    hijacked_matches: list[HijackedJournalMatch] = []
    if candidate_urls:
        active_hijacked = (
            hijacked_index if hijacked_index is not None else default_hijacked_journal_index()
        )
        hijacked_matches = active_hijacked.check_urls(candidate_urls)
        for match in hijacked_matches:
            signals.append(
                f"HIJACKED_JOURNAL_SUSPECTED: {match.matched_host} "
                f"(matches {match.entry.hijacked_domain}: {match.entry.hijacked_journal_name})"
            )

    return RetractionCheckResult(
        status=status,
        reason="; ".join(dict.fromkeys(reasons)) if reasons else None,
        retraction_doi=retraction_doi,
        retraction_date=retraction_date,
        retraction_source=retraction_source,
        matched_record=matched_record,
        sources_consulted=sources_consulted,
        signals=signals,
        reinstated=reinstated,
        hijacked_matches=hijacked_matches,
    )
