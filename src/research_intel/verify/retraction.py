"""Offline Retraction Watch CSV cache loader, updater, and multi-source retraction cross-check.

Implements ADR-009 & ADR-010 (EXT-06):
- Uses Crossref's open Retraction Watch CSV (``gitlab.com/crossref/retraction-watch-data``)
  with explicit attribution to Crossref and Retraction Watch / Center for Scientific Integrity.
- Cross-checks offline CSV against live Crossref ``update-to``/``updated-by`` and OpenAlex
  ``is_retracted`` signals (fail-closed precedence: retracted > expression_of_concern > corrected).
"""

from __future__ import annotations

import csv
import io
import json
import os
import re
import tempfile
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
from research_intel.core.text import norm_words, normalize_doi, text_similarity
from research_intel.core.workspace import Workspace
from research_intel.discovery.http_client import (
    AcademicHttpClient,
    ProviderRecord,
    canonical_cache_url,
)
from research_intel.schemas.catalog import AuthoritySource, RetractionStatus
from research_intel.schemas.common import utc_now_iso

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

_INVALID_DOI_MARKERS: frozenset[str] = frozenset({"", "unavailable", "n/a", "na", "none", "null"})
_EMBEDDED_DOI_RE = re.compile(r"\b(10\.[0-9]{4,9}/[^\s),;]+)")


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


def _clean_csv_doi(raw: str | None) -> str | None:
    if not raw:
        return None
    stripped = raw.strip()
    if stripped.lower() in _INVALID_DOI_MARKERS:
        return None
    return normalize_doi(stripped)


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


class RetractionWatchIndex:
    """In-memory index over the offline Retraction Watch CSV cache."""

    def __init__(self, records: Sequence[RetractionRecord] = ()) -> None:
        self.records: list[RetractionRecord] = list(records)
        self._by_doi: dict[str, RetractionRecord] = {}
        self._by_title: dict[str, list[RetractionRecord]] = {}
        for rec in self.records:
            if rec.original_paper_doi:
                # Keep the strictest status if multiple rows reference the same DOI
                existing = self._by_doi.get(rec.original_paper_doi)
                if existing is None or _status_rank(rec.status) > _status_rank(existing.status):
                    self._by_doi[rec.original_paper_doi] = rec
            norm_t = norm_words(rec.title)
            if norm_t:
                self._by_title.setdefault(norm_t, []).append(rec)

    @property
    def record_count(self) -> int:
        return len(self.records)

    @property
    def doi_count(self) -> int:
        return len(self._by_doi)

    def lookup(
        self,
        *,
        doi: str | None = None,
        title: str | None = None,
    ) -> RetractionRecord | None:
        """Look up a paper by normalized DOI (exact) or folded title (exact/high similarity)."""
        norm_doi = normalize_doi(doi)
        if norm_doi and norm_doi in self._by_doi:
            return self._by_doi[norm_doi]

        norm_title = norm_words(title)
        if not norm_title:
            return None
        exact = self._by_title.get(norm_title)
        if exact:
            return max(exact, key=lambda r: _status_rank(r.status))

        # Guarded high-threshold fuzzy match only for sufficiently descriptive titles
        if len(norm_title) >= 24:
            best_rec: RetractionRecord | None = None
            best_score = 0.0
            for candidate_title, bucket in self._by_title.items():
                max_len_diff = max(12, int(len(norm_title) * 0.2))
                if abs(len(candidate_title) - len(norm_title)) > max_len_diff:
                    continue
                score = text_similarity(norm_title, candidate_title)
                if score >= 0.94 and score > best_score:
                    best_score = score
                    best_rec = max(bucket, key=lambda r: _status_rank(r.status))
            return best_rec
        return None


def _status_rank(status: RetractionStatus) -> int:
    ranks: dict[RetractionStatus, int] = {
        "unchecked": 0,
        "clean": 1,
        "corrected_notice": 2,
        "expression_of_concern": 3,
        "retracted": 4,
    }
    return ranks.get(status, 0)


def _parse_retraction_watch_reader(reader: csv.DictReader[str]) -> RetractionWatchIndex:
    if not reader.fieldnames:
        raise ValueError("Retraction Watch CSV is empty or missing a header row.")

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
            )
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
    """Update ``.research/cache/retraction_watch.csv`` from a local CSV file or Crossref GitLab."""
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
        try:
            if hasattr(client, "download_to_file"):
                _, new_etag, not_modified = client.download_to_file(
                    url,
                    target,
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
                write_text_utf8(target, res.payload)
                new_etag = res.headers.get("etag") if isinstance(res.headers, dict) else None
        finally:
            if own_http:
                client.close()

        index = parse_retraction_watch_csv_file(target)
        _write_cached_etag(etag_path, url, new_etag)
        origin = url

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
    rw_index: RetractionWatchIndex | None = None,
    provider_records: Sequence[ProviderRecord] = (),
) -> RetractionCheckResult:
    """Cross-check offline Retraction Watch CSV, Crossref ``update-to``, and OpenAlex."""
    status: RetractionStatus = "unchecked"
    reasons: list[str] = []
    signals: list[str] = []
    sources_consulted: list[AuthoritySource] = []
    matched_record: RetractionRecord | None = None
    retraction_doi: str | None = None
    retraction_date: str | None = None
    retraction_source: str | None = None

    if rw_index is not None:
        sources_consulted.append("retraction_watch_offline")
        rw_match = rw_index.lookup(doi=doi, title=title)
        if rw_match is not None:
            matched_record = rw_match
            retraction_doi = rw_match.retraction_doi
            retraction_date = rw_match.retraction_date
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

    for rec in provider_records:
        if rec.provider not in sources_consulted:
            sources_consulted.append(rec.provider)
        if rec.retraction_status != "unchecked":
            prev_rank = _status_rank(status)
            new_rank = _status_rank(rec.retraction_status)
            if new_rank > prev_rank:
                status = rec.retraction_status
            if rec.retraction_status in ("retracted", "expression_of_concern", "corrected_notice"):
                if retraction_source is None or new_rank > prev_rank:
                    retraction_source = rec.provider
                if retraction_doi is None and rec.retraction_reason:
                    m_doi = _EMBEDDED_DOI_RE.search(rec.retraction_reason)
                    if m_doi:
                        retraction_doi = normalize_doi(m_doi.group(1))
                detail = rec.retraction_reason or f"{rec.provider}: {rec.retraction_status}"
                reasons.append(detail)
                signals.append(detail)

    return RetractionCheckResult(
        status=status,
        reason="; ".join(dict.fromkeys(reasons)) if reasons else None,
        retraction_doi=retraction_doi,
        retraction_date=retraction_date,
        retraction_source=retraction_source,
        matched_record=matched_record,
        sources_consulted=sources_consulted,
        signals=signals,
    )
