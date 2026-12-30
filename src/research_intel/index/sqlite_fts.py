"""Disposable SQLite + FTS5 derived index with incremental delta sync & bilingual TR/EN recall.

Uses Python stdlib ``sqlite3`` exclusively (zero external DB dependencies), storing an
external-content ``docs_content`` table backed by ``docs_fts`` (``prefix='3 4'``,
``UNINDEXED`` raw ``title``/``body``, indexed ``title_folded``/``body_folded``/``title_stem``/
``body_stem``) plus a ``docs_trigram`` zero-hit fallback virtual table inside the git-ignored
``.research/index.db`` WAL database. Incremental ``sync_index`` preserves sibling ``docs_vec``
and ``docs_vec_meta`` semantic tables intact across updates.
"""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import sys
import tempfile
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from research_intel.core.io_utils import (
    atomic_replace,
    read_json,
    read_jsonl,
    sha256_bytes,
    sha256_file,
    workspace_file_lock,
)
from research_intel.core.text import fold_tr
from research_intel.core.workspace import Workspace
from research_intel.knowledge.search_mem import (
    EXCLUDED_LIFECYCLE_STATUSES,
    EXCLUDED_SOURCE_TIERS,
    SearchHit,
    SearchKind,
    extract_query_term_pairs,
    stem_text_tokens,
    tokenize_tr,
)
from research_intel.schemas.common import EvidenceTier, utc_now_iso

IndexKind = Literal["all", "source", "evidence", "claim"]
RecommendedBackend = Literal["in_memory", "sqlite_fts5", "sqlite_vec_hybrid"]
SyncMode = Literal["full", "incremental", "noop"]

INDEX_SCHEMA_VERSION = "2.0.0"
_FTS_LAYOUT_VERSION = "3"
FTS5_AUTO_THRESHOLD = 500
SEMANTIC_OPTIN_THRESHOLD = 2000

_EMPTY_SHA256 = sha256_bytes(b"")
_VALID_KINDS: frozenset[str] = frozenset({"all", "source", "evidence", "claim"})
_VALID_SINGLE_KINDS: frozenset[str] = frozenset({"source", "evidence", "claim"})
_REQUIRED_V3_TABLES: frozenset[str] = frozenset(
    {
        "index_meta",
        "sources_meta",
        "evidence_meta",
        "claims_meta",
        "docs_content",
        "docs_fts",
        "docs_trigram",
    }
)

# Column weights for external-content docs_fts:
# (kind, record_id, source_id, title, title_folded, body, body_folded, title_stem, body_stem)
_BM25_WEIGHTS = (0.0, 0.0, 0.0, 0.0, 4.0, 0.0, 1.5, 2.0, 0.7)
_TRIGRAM_BM25_WEIGHTS = (3.0, 1.0)
SQLITE_BUSY_TIMEOUT_MS = 5000

_EXCLUDED_SOURCE_TIERS: tuple[str, ...] = EXCLUDED_SOURCE_TIERS
_EXCLUDED_LIFECYCLE_STATUSES: tuple[str, ...] = EXCLUDED_LIFECYCLE_STATUSES
_EXCLUDED_SOURCE_TIERS_SET: frozenset[str] = frozenset(_EXCLUDED_SOURCE_TIERS)
_EXCLUDED_LIFECYCLE_SET: frozenset[str] = frozenset(_EXCLUDED_LIFECYCLE_STATUSES)

_KIND_MERGE_PRIORITY: dict[str, int] = {"evidence": 0, "claim": 1, "source": 2}
_KIND_BM25_TAU: dict[str, float] = {"evidence": 3.5, "claim": 4.5, "source": 6.0}
_KIND_SCORE_BOOST: dict[str, float] = {"evidence": 1.00, "claim": 0.98, "source": 0.96}


# Primary SQLite error codes (sqlite_errorcode & 0xFF):
# Non-corruption operational/transient/resource errors that must NEVER trigger DB unlink/wipe:
# 3=PERM, 5=BUSY, 6=LOCKED, 7=NOMEM, 8=READONLY, 9=INTERRUPT, 13=FULL
_SQLITE_NON_CORRUPTION_PRIMARY_CODES: frozenset[int] = frozenset({3, 5, 6, 7, 8, 9, 13})
# Definite corruption / format errors eligible for atomic rebuild recovery:
# 11=CORRUPT, 24=FORMAT, 26=NOTADB
_SQLITE_CORRUPTION_PRIMARY_CODES: frozenset[int] = frozenset({11, 24, 26})
_SQLITE_CORRUPTION_MARKERS: tuple[str, ...] = (
    "failed quick_check",
    "malformed",
    "not a database",
    "corrupt",
)


def _is_sqlite_corruption_error(exc: sqlite3.DatabaseError) -> bool:
    """Return True only when ``exc`` indicates database file/page corruption.

    Non-corruption operational errors (``PERM``/``BUSY``/``LOCKED``/``NOMEM``/``READONLY``/
    ``INTERRUPT``/``FULL``) and API/constraint bugs (``ProgrammingError``/``IntegrityError``)
    always return ``False`` so callers re-raise instead of unlinking live WAL sidecars or
    wiping sibling ``docs_vec*`` tables.
    """
    if isinstance(exc, (sqlite3.ProgrammingError, sqlite3.IntegrityError)):
        return False
    raw_code = getattr(exc, "sqlite_errorcode", None)
    if isinstance(raw_code, int) and not isinstance(raw_code, bool):
        primary = raw_code & 0xFF
        if primary in _SQLITE_NON_CORRUPTION_PRIMARY_CODES:
            return False
        if primary in _SQLITE_CORRUPTION_PRIMARY_CODES:
            return True
    msg = str(exc).lower()
    return any(marker in msg for marker in _SQLITE_CORRUPTION_MARKERS)


def _connect_sqlite(
    db_path: Path | str,
    *,
    enable_wal: bool = True,
    isolation_level: Literal["DEFERRED", "EXCLUSIVE", "IMMEDIATE"] | None = "DEFERRED",
) -> sqlite3.Connection:
    conn = sqlite3.connect(
        str(db_path),
        timeout=SQLITE_BUSY_TIMEOUT_MS / 1000.0,
        isolation_level=isolation_level,
    )
    try:
        conn.execute(f"PRAGMA busy_timeout = {SQLITE_BUSY_TIMEOUT_MS};")
        if enable_wal:
            jm_row = conn.execute("PRAGMA journal_mode;").fetchone()
            if jm_row is None or str(jm_row[0]).lower() != "wal":
                conn.execute("PRAGMA journal_mode = WAL;")
            conn.execute("PRAGMA synchronous = NORMAL;")
    except BaseException:
        conn.close()
        raise
    return conn


class IndexBuildStats(BaseModel):
    """Summary metrics produced by ``rebuild_index`` and ``sync_index``."""

    model_config = ConfigDict(extra="forbid")

    db_path: str
    schema_version: str = INDEX_SCHEMA_VERSION
    built_at: str
    sources_count: int = Field(..., ge=0)
    evidence_count: int = Field(..., ge=0)
    claims_count: int = Field(..., ge=0)
    total_docs: int = Field(..., ge=0)
    db_size_bytes: int = Field(..., ge=0)
    elapsed_ms: float = Field(..., ge=0.0)
    fts5_auto_threshold: int = FTS5_AUTO_THRESHOLD
    semantic_optin_threshold: int = SEMANTIC_OPTIN_THRESHOLD
    fts5_threshold_exceeded: bool
    semantic_threshold_exceeded: bool
    recommended_backend: RecommendedBackend
    fingerprint_sha256: str
    sync_mode: SyncMode = "full"
    inserted_docs: int = Field(default=0, ge=0)
    updated_docs: int = Field(default=0, ge=0)
    deleted_docs: int = Field(default=0, ge=0)
    unchanged_docs: int = Field(default=0, ge=0)


class CanonicalFileState(BaseModel):
    """Filesystem mtime/size/hash snapshot of one canonical store file."""

    model_config = ConfigDict(extra="forbid")

    path: str
    exists: bool
    size_bytes: int = Field(default=0, ge=0)
    mtime_ns: int | None = None
    sha256: str


class IndexStatus(BaseModel):
    """Health, scale-threshold, and staleness report for ``.research/index.db``."""

    model_config = ConfigDict(extra="forbid")

    db_path: str
    exists: bool
    is_stale: bool
    stale_reasons: list[str] = Field(default_factory=list)
    schema_version: str | None = None
    built_at: str | None = None
    db_size_bytes: int = Field(default=0, ge=0)
    sources_count: int = Field(..., ge=0)
    evidence_count: int = Field(..., ge=0)
    claims_count: int = Field(..., ge=0)
    total_docs: int = Field(..., ge=0)
    indexed_sources_count: int | None = None
    indexed_evidence_count: int | None = None
    indexed_claims_count: int | None = None
    indexed_total_docs: int | None = None
    fts5_auto_threshold: int = FTS5_AUTO_THRESHOLD
    semantic_optin_threshold: int = SEMANTIC_OPTIN_THRESHOLD
    fts5_threshold_exceeded: bool
    semantic_threshold_exceeded: bool
    recommended_backend: RecommendedBackend
    canonical_fingerprint_sha256: str
    indexed_fingerprint_sha256: str | None = None
    canonical_files: dict[str, CanonicalFileState] = Field(default_factory=dict)


@dataclass(frozen=True)
class _PreparedDoc:
    kind: SearchKind
    record_id: str
    source_id: str | None
    evidence_tier: str | None
    is_excluded: int
    title_text: str
    body_text: str
    content_sha256: str
    meta_row: tuple[Any, ...]


def index_db_path(ws: Workspace) -> Path:
    """Return the path to the git-ignored disposable index database ``.research/index.db``."""
    return ws.research_dir / "index.db"


def _truncate(text: str, max_len: int = 220) -> str:
    compact = " ".join(text.split())
    if len(compact) <= max_len:
        return compact
    return compact[: max_len - 1].rstrip() + "…"


def _recommended_backend(total_docs: int) -> RecommendedBackend:
    if total_docs > SEMANTIC_OPTIN_THRESHOLD:
        return "sqlite_vec_hybrid"
    if total_docs > FTS5_AUTO_THRESHOLD:
        return "sqlite_fts5"
    return "in_memory"


def _canonical_store_paths(ws: Workspace) -> dict[str, Path]:
    return {
        "catalog": ws.catalog_path,
        "evidence": ws.evidence_path,
        "claims": ws.claims_path,
    }


def _stat_canonical_files(ws: Workspace) -> dict[str, dict[str, int | bool | None]]:
    stats: dict[str, dict[str, int | bool | None]] = {}
    for name, path in _canonical_store_paths(ws).items():
        try:
            st = path.stat()
            stats[name] = {
                "exists": True,
                "size_bytes": int(st.st_size),
                "mtime_ns": int(st.st_mtime_ns),
            }
        except FileNotFoundError:
            stats[name] = {
                "exists": False,
                "size_bytes": 0,
                "mtime_ns": None,
            }
    return stats


def _encode_file_stats(stats: dict[str, dict[str, int | bool | None]]) -> str:
    return json.dumps(stats, sort_keys=True, separators=(",", ":"))


def _decode_file_stats(raw: str | None) -> dict[str, dict[str, int | bool | None]]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _hash_store_file(path: Path) -> str:
    return sha256_file(path) if path.is_file() else _EMPTY_SHA256


def _compute_fingerprint(cat_sha: str, ev_sha: str, clm_sha: str) -> str:
    return sha256_bytes(f"catalog:{cat_sha}|evidence:{ev_sha}|claims:{clm_sha}".encode())


def _snapshot_canonical_files(ws: Workspace) -> tuple[dict[str, CanonicalFileState], str]:
    targets = _canonical_store_paths(ws)
    states: dict[str, CanonicalFileState] = {}
    shas: dict[str, str] = {}
    for name, path in targets.items():
        if path.is_file():
            st = path.stat()
            digest = sha256_file(path)
            states[name] = CanonicalFileState(
                path=str(path),
                exists=True,
                size_bytes=int(st.st_size),
                mtime_ns=int(st.st_mtime_ns),
                sha256=digest,
            )
        else:
            digest = _EMPTY_SHA256
            states[name] = CanonicalFileState(
                path=str(path),
                exists=False,
                size_bytes=0,
                mtime_ns=None,
                sha256=digest,
            )
        shas[name] = digest

    fingerprint = _compute_fingerprint(shas["catalog"], shas["evidence"], shas["claims"])
    return states, fingerprint


_TRIGGER_DDL_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TRIGGER IF NOT EXISTS docs_content_ai AFTER INSERT ON docs_content BEGIN
        INSERT INTO docs_fts(
            rowid, kind, record_id, source_id,
            title, title_folded, body, body_folded, title_stem, body_stem
        ) VALUES (
            new.doc_rowid, new.kind, new.record_id, new.source_id,
            new.title, new.title_folded, new.body, new.body_folded,
            new.title_stem, new.body_stem
        );
        INSERT INTO docs_trigram(rowid, title_folded, body_folded)
        VALUES (new.doc_rowid, new.title_folded, new.body_folded);
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS docs_content_ad AFTER DELETE ON docs_content BEGIN
        INSERT INTO docs_fts(
            docs_fts, rowid, kind, record_id, source_id,
            title, title_folded, body, body_folded, title_stem, body_stem
        ) VALUES (
            'delete', old.doc_rowid, old.kind, old.record_id, old.source_id,
            old.title, old.title_folded, old.body, old.body_folded,
            old.title_stem, old.body_stem
        );
        INSERT INTO docs_trigram(docs_trigram, rowid, title_folded, body_folded)
        VALUES ('delete', old.doc_rowid, old.title_folded, old.body_folded);
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS docs_content_au
    AFTER UPDATE OF
        kind, record_id, source_id, title, body,
        title_folded, body_folded, title_stem, body_stem
    ON docs_content BEGIN
        INSERT INTO docs_fts(
            docs_fts, rowid, kind, record_id, source_id,
            title, title_folded, body, body_folded, title_stem, body_stem
        ) VALUES (
            'delete', old.doc_rowid, old.kind, old.record_id, old.source_id,
            old.title, old.title_folded, old.body, old.body_folded,
            old.title_stem, old.body_stem
        );
        INSERT INTO docs_fts(
            rowid, kind, record_id, source_id,
            title, title_folded, body, body_folded, title_stem, body_stem
        ) VALUES (
            new.doc_rowid, new.kind, new.record_id, new.source_id,
            new.title, new.title_folded, new.body, new.body_folded,
            new.title_stem, new.body_stem
        );
        INSERT INTO docs_trigram(docs_trigram, rowid, title_folded, body_folded)
        VALUES ('delete', old.doc_rowid, old.title_folded, old.body_folded);
        INSERT INTO docs_trigram(rowid, title_folded, body_folded)
        VALUES (new.doc_rowid, new.title_folded, new.body_folded);
    END
    """,
)

_SCHEMA_DDL_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS index_meta (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS sources_meta (
        record_id TEXT PRIMARY KEY,
        citekey TEXT NOT NULL,
        doi TEXT,
        title TEXT NOT NULL,
        title_folded TEXT NOT NULL,
        authors TEXT NOT NULL,
        year INTEGER,
        doc_type TEXT,
        container_title TEXT,
        evidence_tier TEXT NOT NULL,
        verification_status TEXT NOT NULL,
        retraction_status TEXT NOT NULL,
        vor_status TEXT NOT NULL,
        lifecycle_status TEXT NOT NULL,
        snippet TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_sources_meta_tier ON sources_meta(evidence_tier)",
    "CREATE INDEX IF NOT EXISTS idx_sources_meta_doi ON sources_meta(doi)",
    """
    CREATE TABLE IF NOT EXISTS evidence_meta (
        record_id TEXT PRIMARY KEY,
        source_id TEXT NOT NULL,
        kind TEXT NOT NULL,
        evidence_tier TEXT NOT NULL,
        anchor_status TEXT NOT NULL,
        anchor_verified INTEGER NOT NULL,
        page_no INTEGER,
        section_path TEXT,
        data_origin TEXT NOT NULL,
        title TEXT NOT NULL,
        snippet TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_evidence_meta_tier ON evidence_meta(evidence_tier)",
    "CREATE INDEX IF NOT EXISTS idx_evidence_meta_source ON evidence_meta(source_id)",
    """
    CREATE TABLE IF NOT EXISTS claims_meta (
        record_id TEXT PRIMARY KEY,
        modality TEXT NOT NULL,
        strongest_evidence_tier TEXT NOT NULL,
        entailment_status TEXT NOT NULL,
        question_id TEXT,
        linked_evidence_ids TEXT NOT NULL,
        title TEXT NOT NULL,
        snippet TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_claims_meta_tier ON claims_meta(strongest_evidence_tier)",
    """
    CREATE TABLE IF NOT EXISTS docs_content (
        doc_rowid INTEGER PRIMARY KEY AUTOINCREMENT,
        doc_id TEXT NOT NULL UNIQUE,
        kind TEXT NOT NULL,
        record_id TEXT NOT NULL,
        source_id TEXT,
        evidence_tier TEXT,
        is_excluded INTEGER NOT NULL DEFAULT 0,
        title TEXT NOT NULL,
        body TEXT NOT NULL,
        title_folded TEXT NOT NULL,
        body_folded TEXT NOT NULL,
        title_stem TEXT NOT NULL,
        body_stem TEXT NOT NULL,
        content_sha256 TEXT NOT NULL,
        UNIQUE(kind, record_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_docs_content_kind_rec ON docs_content(kind, record_id)",
    "CREATE INDEX IF NOT EXISTS idx_docs_content_kind_excl ON docs_content(kind, is_excluded)",
    "CREATE INDEX IF NOT EXISTS idx_docs_content_tier ON docs_content(evidence_tier)",
    "CREATE INDEX IF NOT EXISTS idx_docs_content_source ON docs_content(source_id)",
    """
    CREATE VIRTUAL TABLE IF NOT EXISTS docs_fts USING fts5(
        kind UNINDEXED,
        record_id UNINDEXED,
        source_id UNINDEXED,
        title UNINDEXED,
        title_folded,
        body UNINDEXED,
        body_folded,
        title_stem,
        body_stem,
        content='docs_content',
        content_rowid='doc_rowid',
        prefix='3 4',
        tokenize='unicode61 remove_diacritics 2'
    )
    """,
    """
    CREATE VIRTUAL TABLE IF NOT EXISTS docs_trigram USING fts5(
        title_folded,
        body_folded,
        content='docs_content',
        content_rowid='doc_rowid',
        tokenize='trigram'
    )
    """,
)


def _create_triggers(conn: sqlite3.Connection) -> None:
    for stmt in _TRIGGER_DDL_STATEMENTS:
        conn.execute(stmt)


def _init_schema(conn: sqlite3.Connection, *, with_triggers: bool = True) -> None:
    for stmt in _SCHEMA_DDL_STATEMENTS:
        conn.execute(stmt)
    if with_triggers:
        _create_triggers(conn)


def _load_raw_sources(ws: Workspace) -> list[dict[str, Any]]:
    if not ws.catalog_path.is_file():
        return []
    raw = read_json(ws.catalog_path)
    if not isinstance(raw, dict):
        raise ValueError(f"Malformed catalog JSON in {ws.catalog_path}: expected JSON object.")
    sources = raw.get("sources", [])
    if not isinstance(sources, list):
        raise ValueError(f"Malformed catalog JSON in {ws.catalog_path}: 'sources' must be a list.")
    out: list[dict[str, Any]] = []
    for idx, item in enumerate(sources):
        if not isinstance(item, dict) or not item.get("source_id"):
            raise ValueError(
                f"Malformed catalog entry #{idx} in {ws.catalog_path}: missing source_id."
            )
        out.append(item)
    return out


def _load_raw_evidence(ws: Workspace) -> list[dict[str, Any]]:
    rows = read_jsonl(ws.evidence_path)
    for idx, item in enumerate(rows):
        if not item.get("evidence_id") or not item.get("source_id"):
            raise ValueError(
                f"Malformed evidence record #{idx} in {ws.evidence_path}: "
                "missing evidence_id/source_id."
            )
    return rows


def _load_raw_claims(ws: Workspace) -> list[dict[str, Any]]:
    rows = read_jsonl(ws.claims_path)
    for idx, item in enumerate(rows):
        if not item.get("claim_id"):
            raise ValueError(
                f"Malformed claim record #{idx} in {ws.claims_path}: missing claim_id."
            )
    return rows


def _format_raw_authors(csl: dict[str, Any]) -> str:
    authors = csl.get("author")
    if not isinstance(authors, list) or not authors:
        return ""
    names: list[str] = []
    for author in authors:
        if not isinstance(author, dict):
            continue
        literal = author.get("literal")
        if literal:
            names.append(str(literal))
        else:
            parts = [str(p) for p in (author.get("family"), author.get("given")) if p]
            if parts:
                names.append(" ".join(parts))
    return ", ".join(names)


def _extract_raw_year(csl: dict[str, Any]) -> int | None:
    issued = csl.get("issued")
    if not isinstance(issued, dict):
        return None
    date_parts = issued.get("date-parts") or issued.get("date_parts")
    if isinstance(date_parts, list) and date_parts and isinstance(date_parts[0], list):
        if date_parts[0]:
            try:
                return int(date_parts[0][0])
            except (TypeError, ValueError):
                return None
    return None


def _prepare_source_docs(raw_sources: list[dict[str, Any]]) -> dict[str, _PreparedDoc]:
    prepared: dict[str, _PreparedDoc] = {}
    for src in raw_sources:
        source_id = str(src["source_id"])
        citekey = str(src.get("citekey") or "")
        csl = src.get("csl")
        if not isinstance(csl, dict):
            csl = {}
        identifiers = src.get("identifiers")
        if not isinstance(identifiers, dict):
            identifiers = {}
        verification = src.get("verification")
        if not isinstance(verification, dict):
            verification = {}

        authors = _format_raw_authors(csl)
        year = _extract_raw_year(csl)
        year_str = str(year) if year is not None else ""
        doi = str(identifiers.get("doi") or csl.get("DOI") or "")
        title = str(csl.get("title") or "")
        doc_type = csl.get("type")
        container_title = csl.get("container-title") or csl.get("container_title")
        abstract = csl.get("abstract") or ""
        tags_raw = src.get("tags")
        tags_str = " ".join(str(t) for t in tags_raw) if isinstance(tags_raw, list) else ""

        evidence_tier = str(src.get("evidence_tier") or "UNVERIFIED_BLOCKED")
        verification_status = str(verification.get("status") or "not_found")
        retraction_status = str(verification.get("retraction_status") or "unchecked")
        vor_status = str(verification.get("vor_status") or "unknown")
        lifecycle_status = str(src.get("lifecycle_status") or "candidate")
        is_excluded = int(
            evidence_tier in _EXCLUDED_SOURCE_TIERS_SET
            or lifecycle_status in _EXCLUDED_LIFECYCLE_SET
        )

        title_text = " ".join(
            p
            for p in (source_id, citekey, title, authors, year_str, doi, tags_str)
            if p
        )
        body_text = " ".join(
            p for p in (str(container_title) if container_title else "", str(abstract)) if p
        )
        snippet_raw = (
            str(abstract)
            if abstract
            else f"{authors} ({year_str}) {container_title or ''}"
        )
        snippet = _truncate(snippet_raw)

        # Hash all indexed text + metadata so metadata-only changes (e.g. retraction) update too.
        hash_material = "\x1f".join(
            (
                "source",
                source_id,
                citekey,
                doi,
                title,
                authors,
                year_str,
                str(doc_type or ""),
                str(container_title or ""),
                evidence_tier,
                verification_status,
                retraction_status,
                vor_status,
                lifecycle_status,
                str(is_excluded),
                title_text,
                body_text,
                snippet,
            )
        )
        content_sha = sha256_bytes(hash_material.encode("utf-8"))
        meta_row = (
            source_id,
            citekey,
            doi or None,
            title,
            "",  # title_folded computed lazily only when inserting/updating
            authors,
            year,
            str(doc_type) if doc_type is not None else None,
            str(container_title) if container_title is not None else None,
            evidence_tier,
            verification_status,
            retraction_status,
            vor_status,
            lifecycle_status,
            snippet,
        )
        prepared[source_id] = _PreparedDoc(
            kind="source",
            record_id=source_id,
            source_id=source_id,
            evidence_tier=evidence_tier,
            is_excluded=is_excluded,
            title_text=title_text,
            body_text=body_text,
            content_sha256=content_sha,
            meta_row=meta_row,
        )
    return prepared


def _prepare_evidence_docs(
    raw_evidence: list[dict[str, Any]],
    excluded_source_ids: set[str],
) -> dict[str, _PreparedDoc]:
    prepared: dict[str, _PreparedDoc] = {}
    for ev in raw_evidence:
        evidence_id = str(ev["evidence_id"])
        source_id = str(ev["source_id"])
        ev_kind = str(ev.get("kind") or "quote")
        evidence_tier = str(ev.get("evidence_tier") or "L3_METADATA_CITED")
        verbatim_quote = str(ev.get("verbatim_quote") or "")
        surrounding_context = str(ev.get("surrounding_context") or "")
        structured_values = ev.get("structured_values")
        if isinstance(structured_values, dict):
            struct_text = " ".join(
                f"{k} {v}" for k, v in sorted(structured_values.items()) if v is not None
            )
        else:
            struct_text = ""

        anchor = ev.get("anchor")
        if not isinstance(anchor, dict):
            anchor = {}
        anchor_status = str(anchor.get("anchor_status") or "unverified")
        anchor_verified = 1 if bool(ev.get("anchor_verified", False)) else 0
        page_no_raw = anchor.get("page_no")
        page_no = int(page_no_raw) if isinstance(page_no_raw, int) else None
        section_path_raw = anchor.get("section_path")
        section_path = str(section_path_raw) if section_path_raw is not None else None
        data_origin = str(ev.get("data_origin") or "literature_extracted")

        display_title = f"[{ev_kind}] {source_id}"
        title_text = f"{evidence_id} {source_id} {ev_kind} {verbatim_quote}"
        body_parts = (surrounding_context, struct_text, section_path or "")
        body_text = " ".join(p for p in body_parts if p)
        snippet = _truncate(verbatim_quote)
        is_excluded = int(
            evidence_tier in _EXCLUDED_SOURCE_TIERS_SET or source_id in excluded_source_ids
        )

        hash_material = "\x1f".join(
            (
                "evidence",
                evidence_id,
                source_id,
                ev_kind,
                evidence_tier,
                anchor_status,
                str(anchor_verified),
                "" if page_no is None else str(page_no),
                section_path or "",
                data_origin,
                str(is_excluded),
                title_text,
                body_text,
                snippet,
            )
        )
        content_sha = sha256_bytes(hash_material.encode("utf-8"))
        meta_row = (
            evidence_id,
            source_id,
            ev_kind,
            evidence_tier,
            anchor_status,
            anchor_verified,
            page_no,
            section_path,
            data_origin,
            display_title,
            snippet,
        )
        prepared[evidence_id] = _PreparedDoc(
            kind="evidence",
            record_id=evidence_id,
            source_id=source_id,
            evidence_tier=evidence_tier,
            is_excluded=is_excluded,
            title_text=title_text,
            body_text=body_text,
            content_sha256=content_sha,
            meta_row=meta_row,
        )
    return prepared


def _prepare_claim_docs(raw_claims: list[dict[str, Any]]) -> dict[str, _PreparedDoc]:
    prepared: dict[str, _PreparedDoc] = {}
    for clm in raw_claims:
        claim_id = str(clm["claim_id"])
        modality = str(clm.get("modality") or "descriptive")
        statement = str(clm.get("statement") or "")
        strongest_tier = str(clm.get("strongest_evidence_tier") or "L3_METADATA_CITED")
        question_id_raw = clm.get("question_id")
        question_id = str(question_id_raw) if question_id_raw is not None else None

        links = clm.get("evidence_links")
        ev_ids: list[str] = []
        if isinstance(links, list):
            for link in links:
                if isinstance(link, dict) and link.get("evidence_id"):
                    ev_ids.append(str(link["evidence_id"]))
        ev_ids_str = " ".join(ev_ids)

        caveats_raw = clm.get("scope_caveats")
        caveats = [str(c) for c in caveats_raw] if isinstance(caveats_raw, list) else []

        entailment = clm.get("entailment")
        if not isinstance(entailment, dict):
            entailment = {}
        entailment_status = str(entailment.get("status") or "PENDING")
        rationale = str(entailment.get("rationale") or "")

        display_title = f"[{modality}] {claim_id}"
        title_text = f"{claim_id} {modality} {statement}"
        body_text = " ".join(p for p in (*caveats, ev_ids_str, rationale) if p)
        snippet = _truncate(statement)
        is_excluded = int(strongest_tier in _EXCLUDED_SOURCE_TIERS_SET)

        hash_material = "\x1f".join(
            (
                "claim",
                claim_id,
                modality,
                strongest_tier,
                entailment_status,
                question_id or "",
                ",".join(ev_ids),
                str(is_excluded),
                title_text,
                body_text,
                snippet,
            )
        )
        content_sha = sha256_bytes(hash_material.encode("utf-8"))
        meta_row = (
            claim_id,
            modality,
            strongest_tier,
            entailment_status,
            question_id,
            ",".join(ev_ids),
            display_title,
            snippet,
        )
        prepared[claim_id] = _PreparedDoc(
            kind="claim",
            record_id=claim_id,
            source_id=None,
            evidence_tier=strongest_tier,
            is_excluded=is_excluded,
            title_text=title_text,
            body_text=body_text,
            content_sha256=content_sha,
            meta_row=meta_row,
        )
    return prepared


def _fold_and_stem_doc(doc: _PreparedDoc) -> tuple[str, str, str, str]:
    title_folded = fold_tr(doc.title_text, ascii_fold=True)
    body_folded = fold_tr(doc.body_text, ascii_fold=True)
    title_stem = " ".join(stem_text_tokens(doc.title_text))
    body_stem = " ".join(stem_text_tokens(doc.body_text))
    return title_folded, body_folded, title_stem, body_stem


def _materialize_meta_row(doc: _PreparedDoc) -> tuple[Any, ...]:
    if doc.kind != "source":
        return doc.meta_row
    # Fill lazily computed title_folded on sources_meta (index 4)
    row = list(doc.meta_row)
    row[4] = fold_tr(str(row[3]), ascii_fold=True)
    return tuple(row)


def _upsert_meta_rows(
    conn: sqlite3.Connection,
    kind: SearchKind,
    rows: list[tuple[Any, ...]],
) -> None:
    if not rows:
        return
    if kind == "source":
        conn.executemany(
            """
            INSERT OR REPLACE INTO sources_meta (
                record_id, citekey, doi, title, title_folded, authors, year, doc_type,
                container_title, evidence_tier, verification_status, retraction_status,
                vor_status, lifecycle_status, snippet
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )
    elif kind == "evidence":
        conn.executemany(
            """
            INSERT OR REPLACE INTO evidence_meta (
                record_id, source_id, kind, evidence_tier, anchor_status, anchor_verified,
                page_no, section_path, data_origin, title, snippet
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )
    else:
        conn.executemany(
            """
            INSERT OR REPLACE INTO claims_meta (
                record_id, modality, strongest_evidence_tier, entailment_status,
                question_id, linked_evidence_ids, title, snippet
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )


def _delete_meta_ids(
    conn: sqlite3.Connection,
    kind: SearchKind,
    record_ids: list[str],
) -> None:
    if not record_ids:
        return
    table = {"source": "sources_meta", "evidence": "evidence_meta", "claim": "claims_meta"}[kind]
    conn.executemany(f"DELETE FROM {table} WHERE record_id = ?", [(rid,) for rid in record_ids])


def _sync_kind_delta(
    conn: sqlite3.Connection,
    kind: SearchKind,
    prepared: dict[str, _PreparedDoc],
) -> tuple[int, int, int, int]:
    """Incrementally sync one kind (``source`` | ``evidence`` | ``claim``) by ``content_sha256``.

    Returns ``(inserted, updated, deleted, unchanged)``.
    """
    existing: dict[str, tuple[int, str]] = {
        str(rec_id): (int(rowid), str(sha))
        for rowid, rec_id, sha in conn.execute(
            "SELECT doc_rowid, record_id, content_sha256 FROM docs_content WHERE kind = ?",
            (kind,),
        ).fetchall()
    }

    inserted_content: list[tuple[Any, ...]] = []
    updated_content: list[tuple[Any, ...]] = []
    meta_upserts: list[tuple[Any, ...]] = []
    unchanged = 0

    for rec_id in sorted(prepared.keys()):
        doc = prepared[rec_id]
        prev = existing.get(rec_id)
        if prev is not None and prev[1] == doc.content_sha256:
            unchanged += 1
            continue

        title_folded, body_folded, title_stem, body_stem = _fold_and_stem_doc(doc)
        meta_upserts.append(_materialize_meta_row(doc))
        if prev is None:
            inserted_content.append(
                (
                    f"{kind}:{rec_id}",
                    kind,
                    rec_id,
                    doc.source_id,
                    doc.evidence_tier,
                    doc.is_excluded,
                    doc.title_text,
                    doc.body_text,
                    title_folded,
                    body_folded,
                    title_stem,
                    body_stem,
                    doc.content_sha256,
                )
            )
        else:
            updated_content.append(
                (
                    doc.source_id,
                    doc.evidence_tier,
                    doc.is_excluded,
                    doc.title_text,
                    doc.body_text,
                    title_folded,
                    body_folded,
                    title_stem,
                    body_stem,
                    doc.content_sha256,
                    prev[0],
                )
            )

    deleted_ids = [rec_id for rec_id in existing if rec_id not in prepared]
    deleted_rowids = [(existing[rec_id][0],) for rec_id in deleted_ids]

    if meta_upserts:
        _upsert_meta_rows(conn, kind, meta_upserts)
    if inserted_content:
        conn.executemany(
            """
            INSERT INTO docs_content (
                doc_id, kind, record_id, source_id, evidence_tier, is_excluded,
                title, body, title_folded, body_folded, title_stem, body_stem, content_sha256
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            inserted_content,
        )
    if updated_content:
        conn.executemany(
            """
            UPDATE docs_content
            SET source_id = ?, evidence_tier = ?, is_excluded = ?,
                title = ?, body = ?, title_folded = ?, body_folded = ?,
                title_stem = ?, body_stem = ?, content_sha256 = ?
            WHERE doc_rowid = ?
            """,
            updated_content,
        )
    if deleted_ids:
        _delete_meta_ids(conn, kind, deleted_ids)
        conn.executemany("DELETE FROM docs_content WHERE doc_rowid = ?", deleted_rowids)

    return len(inserted_content), len(updated_content), len(deleted_ids), unchanged


def _load_excluded_source_ids_from_db(conn: sqlite3.Connection) -> set[str]:
    tier_ph = ", ".join("?" for _ in _EXCLUDED_SOURCE_TIERS)
    lc_ph = ", ".join("?" for _ in _EXCLUDED_LIFECYCLE_STATUSES)
    rows = conn.execute(
        f"""
        SELECT record_id FROM sources_meta
        WHERE evidence_tier IN ({tier_ph}) OR lifecycle_status IN ({lc_ph})
        """,
        [*_EXCLUDED_SOURCE_TIERS, *_EXCLUDED_LIFECYCLE_STATUSES],
    ).fetchall()
    return {str(r[0]) for r in rows}


def _sync_evidence_exclusion_from_sources(conn: sqlite3.Connection) -> None:
    """Propagate source exclusion changes to linked evidence rows without re-tokenizing FTS."""
    tier_ph = ", ".join("?" for _ in _EXCLUDED_SOURCE_TIERS)
    lc_ph = ", ".join("?" for _ in _EXCLUDED_LIFECYCLE_STATUSES)
    params = [
        *_EXCLUDED_SOURCE_TIERS,
        *_EXCLUDED_SOURCE_TIERS,
        *_EXCLUDED_LIFECYCLE_STATUSES,
        *_EXCLUDED_SOURCE_TIERS,
        *_EXCLUDED_SOURCE_TIERS,
        *_EXCLUDED_LIFECYCLE_STATUSES,
    ]
    conn.execute(
        f"""
        UPDATE docs_content
        SET is_excluded = CASE
            WHEN evidence_tier IN ({tier_ph})
              OR EXISTS (
                SELECT 1 FROM sources_meta sm
                WHERE sm.record_id = docs_content.source_id
                  AND (
                    sm.evidence_tier IN ({tier_ph})
                    OR sm.lifecycle_status IN ({lc_ph})
                  )
              )
            THEN 1 ELSE 0
        END
        WHERE kind = 'evidence'
          AND is_excluded != CASE
            WHEN evidence_tier IN ({tier_ph})
              OR EXISTS (
                SELECT 1 FROM sources_meta sm
                WHERE sm.record_id = docs_content.source_id
                  AND (
                    sm.evidence_tier IN ({tier_ph})
                    OR sm.lifecycle_status IN ({lc_ph})
                  )
              )
            THEN 1 ELSE 0
        END
        """,
        params,
    )


def _write_index_meta(
    conn: sqlite3.Connection,
    *,
    built_at: str,
    sources_count: int,
    evidence_count: int,
    claims_count: int,
    fingerprint: str,
    shas: dict[str, str],
    file_stats: dict[str, dict[str, int | bool | None]],
) -> None:
    total_docs = sources_count + evidence_count + claims_count
    meta_entries = [
        ("schema_version", INDEX_SCHEMA_VERSION),
        ("fts_layout_version", _FTS_LAYOUT_VERSION),
        ("built_at", built_at),
        ("sources_count", str(sources_count)),
        ("evidence_count", str(evidence_count)),
        ("claims_count", str(claims_count)),
        ("total_docs", str(total_docs)),
        ("fingerprint_sha256", fingerprint),
        ("catalog_sha256", shas["catalog"]),
        ("evidence_sha256", shas["evidence"]),
        ("claims_sha256", shas["claims"]),
        (
            "catalog_mtime_ns",
            ""
            if file_stats["catalog"]["mtime_ns"] is None
            else str(file_stats["catalog"]["mtime_ns"]),
        ),
        (
            "evidence_mtime_ns",
            ""
            if file_stats["evidence"]["mtime_ns"] is None
            else str(file_stats["evidence"]["mtime_ns"]),
        ),
        (
            "claims_mtime_ns",
            ""
            if file_stats["claims"]["mtime_ns"] is None
            else str(file_stats["claims"]["mtime_ns"]),
        ),
        ("source_files_stat_json", _encode_file_stats(file_stats)),
    ]
    conn.executemany(
        "INSERT OR REPLACE INTO index_meta (key, value) VALUES (?, ?)",
        meta_entries,
    )


_RETRYABLE_WINERRORS: frozenset[int] = frozenset({5, 32})


def _is_retryable_win_unlink_error(exc: OSError) -> bool:
    winerror = getattr(exc, "winerror", None)
    if winerror is not None:
        return int(winerror) in _RETRYABLE_WINERRORS
    return isinstance(exc, PermissionError) and sys.platform == "win32"


def _unlink_sidecar_with_retry(
    path: Path,
    *,
    max_attempts: int = 5,
    base_delay_sec: float = 0.01,
) -> None:
    """Unlink a SQLite sidecar file, retrying transient Windows WinError 5/32 locks."""
    attempts = max(1, int(max_attempts))
    delay = max(0.0, float(base_delay_sec))
    for attempt in range(attempts):
        try:
            path.unlink(missing_ok=True)
            return
        except OSError as exc:
            if attempt + 1 >= attempts or not _is_retryable_win_unlink_error(exc):
                raise
            time.sleep(delay * (2**attempt))


def _cleanup_sqlite_sidecars(path: Path) -> None:
    for suffix in ("", "-journal", "-wal", "-shm"):
        with contextlib.suppress(OSError):
            Path(f"{path}{suffix}").unlink(missing_ok=True)


def _full_build_atomic(ws: Workspace, *, t0: float) -> IndexBuildStats:
    """Build a fresh WAL-enabled ``.research/index.db`` via atomic temp-file swap."""
    target = index_db_path(ws)
    file_stats = _stat_canonical_files(ws)
    paths = _canonical_store_paths(ws)

    # Parse all 3 canonical stores BEFORE creating or mutating any SQLite file.
    raw_sources = _load_raw_sources(ws)
    raw_evidence = _load_raw_evidence(ws)
    raw_claims = _load_raw_claims(ws)

    shas = {name: _hash_store_file(path) for name, path in paths.items()}
    fingerprint = _compute_fingerprint(shas["catalog"], shas["evidence"], shas["claims"])

    src_docs = _prepare_source_docs(raw_sources)
    excluded_sids = {doc.record_id for doc in src_docs.values() if doc.is_excluded}
    ev_docs = _prepare_evidence_docs(raw_evidence, excluded_sids)
    clm_docs = _prepare_claim_docs(raw_claims)

    sources_count = len(src_docs)
    evidence_count = len(ev_docs)
    claims_count = len(clm_docs)
    total_docs = sources_count + evidence_count + claims_count
    built_at = utc_now_iso()

    fd, tmp_name = tempfile.mkstemp(
        prefix=".index_tmp_",
        suffix=".db",
        dir=str(ws.research_dir),
    )
    os.close(fd)
    tmp_path = Path(tmp_name)

    try:
        with contextlib.closing(_connect_sqlite(tmp_path, enable_wal=False)) as conn:
            conn.execute("PRAGMA journal_mode = DELETE;")
            conn.execute("PRAGMA synchronous = OFF;")
            _init_schema(conn, with_triggers=False)
            with conn:
                _sync_kind_delta(conn, "source", src_docs)
                _sync_kind_delta(conn, "evidence", ev_docs)
                _sync_kind_delta(conn, "claim", clm_docs)
                _write_index_meta(
                    conn,
                    built_at=built_at,
                    sources_count=sources_count,
                    evidence_count=evidence_count,
                    claims_count=claims_count,
                    fingerprint=fingerprint,
                    shas=shas,
                    file_stats=file_stats,
                )
                conn.execute("INSERT INTO docs_fts(docs_fts) VALUES('rebuild');")
                conn.execute("INSERT INTO docs_trigram(docs_trigram) VALUES('rebuild');")
            _create_triggers(conn)
            conn.commit()
            # Persist WAL header flag while flushing 100% of pages into tmp_path itself.
            conn.execute("PRAGMA journal_mode = WAL;")
            conn.execute("PRAGMA synchronous = NORMAL;")
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")

        for sidecar_suffix in ("-wal", "-shm"):
            _unlink_sidecar_with_retry(Path(f"{tmp_path}{sidecar_suffix}"))
            _unlink_sidecar_with_retry(Path(f"{target}{sidecar_suffix}"))
        atomic_replace(tmp_path, target)
    except BaseException:
        _cleanup_sqlite_sidecars(tmp_path)
        raise

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    db_size = int(target.stat().st_size) if target.is_file() else 0
    return IndexBuildStats(
        db_path=str(target),
        schema_version=INDEX_SCHEMA_VERSION,
        built_at=built_at,
        sources_count=sources_count,
        evidence_count=evidence_count,
        claims_count=claims_count,
        total_docs=total_docs,
        db_size_bytes=db_size,
        elapsed_ms=elapsed_ms,
        fts5_threshold_exceeded=total_docs > FTS5_AUTO_THRESHOLD,
        semantic_threshold_exceeded=total_docs > SEMANTIC_OPTIN_THRESHOLD,
        recommended_backend=_recommended_backend(total_docs),
        fingerprint_sha256=fingerprint,
        sync_mode="full",
        inserted_docs=total_docs,
        updated_docs=0,
        deleted_docs=0,
        unchanged_docs=0,
    )


_REQUIRED_V3_TRIGGERS: frozenset[str] = frozenset(
    {
        "docs_content_ai",
        "docs_content_ad",
        "docs_content_au",
    }
)


def _rebuild_in_place_wal(ws: Workspace, *, t0: float) -> IndexBuildStats:
    """Rebuild an existing valid SQLite index DB in-place inside ONE ``BEGIN IMMEDIATE`` WAL txn.

    Preserves WAL reader snapshot isolation (zero live ``-wal``/``-shm`` unlinks) and sibling
    ``docs_vec`` / ``docs_vec_meta`` tables. Raises ``sqlite3.DatabaseError`` if ``target`` is
    corrupt or unreadable so callers can fall back cleanly to :func:`_full_build_atomic`.
    """
    target = index_db_path(ws)
    file_stats = _stat_canonical_files(ws)
    paths = _canonical_store_paths(ws)

    # Parse all 3 stores BEFORE opening or mutating SQLite.
    raw_sources = _load_raw_sources(ws)
    raw_evidence = _load_raw_evidence(ws)
    raw_claims = _load_raw_claims(ws)

    shas = {name: _hash_store_file(path) for name, path in paths.items()}
    fingerprint = _compute_fingerprint(shas["catalog"], shas["evidence"], shas["claims"])

    src_docs = _prepare_source_docs(raw_sources)
    excluded_sids = {doc.record_id for doc in src_docs.values() if doc.is_excluded}
    ev_docs = _prepare_evidence_docs(raw_evidence, excluded_sids)
    clm_docs = _prepare_claim_docs(raw_claims)

    sources_count = len(src_docs)
    evidence_count = len(ev_docs)
    claims_count = len(clm_docs)
    total_docs = sources_count + evidence_count + claims_count
    built_at = utc_now_iso()

    with contextlib.closing(
        _connect_sqlite(target, enable_wal=False, isolation_level=None)
    ) as conn:
        qc_row = conn.execute("PRAGMA quick_check(1);").fetchone()
        if qc_row is None or str(qc_row[0]).lower() != "ok":
            raise sqlite3.DatabaseError(f"Index DB failed quick_check: {qc_row!r}")

        jm_row = conn.execute("PRAGMA journal_mode;").fetchone()
        if jm_row is None or str(jm_row[0]).lower() != "wal":
            conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA synchronous = NORMAL;")

        conn.execute("BEGIN IMMEDIATE;")
        try:
            tables = {
                str(r[0])
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            triggers = {
                str(r[0])
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='trigger'"
                ).fetchall()
            }
            meta = (
                {
                    str(k): str(v)
                    for k, v in conn.execute("SELECT key, value FROM index_meta").fetchall()
                }
                if "index_meta" in tables
                else {}
            )
            has_v3_ready = (
                meta.get("schema_version") == INDEX_SCHEMA_VERSION
                and meta.get("fts_layout_version") == _FTS_LAYOUT_VERSION
                and _REQUIRED_V3_TABLES <= tables
                and _REQUIRED_V3_TRIGGERS <= triggers
            )

            if has_v3_ready:
                # Pure DML inside WAL transaction: zero DDL / schema-cookie churn for live readers.
                conn.execute("DELETE FROM sources_meta;")
                conn.execute("DELETE FROM evidence_meta;")
                conn.execute("DELETE FROM claims_meta;")
                conn.execute("DELETE FROM docs_content;")
                _sync_kind_delta(conn, "source", src_docs)
                _sync_kind_delta(conn, "evidence", ev_docs)
                _sync_kind_delta(conn, "claim", clm_docs)
                _write_index_meta(
                    conn,
                    built_at=built_at,
                    sources_count=sources_count,
                    evidence_count=evidence_count,
                    claims_count=claims_count,
                    fingerprint=fingerprint,
                    shas=shas,
                    file_stats=file_stats,
                )
                conn.execute("INSERT INTO docs_fts(docs_fts) VALUES('rebuild');")
                conn.execute("INSERT INTO docs_trigram(docs_trigram) VALUES('rebuild');")
            else:
                conn.execute("DROP TRIGGER IF EXISTS docs_content_ai;")
                conn.execute("DROP TRIGGER IF EXISTS docs_content_ad;")
                conn.execute("DROP TRIGGER IF EXISTS docs_content_au;")
                conn.execute("DROP TABLE IF EXISTS docs_fts;")
                conn.execute("DROP TABLE IF EXISTS docs_trigram;")
                conn.execute("DROP TABLE IF EXISTS docs_content;")
                conn.execute("DROP TABLE IF EXISTS sources_meta;")
                conn.execute("DROP TABLE IF EXISTS evidence_meta;")
                conn.execute("DROP TABLE IF EXISTS claims_meta;")
                _init_schema(conn, with_triggers=False)
                _sync_kind_delta(conn, "source", src_docs)
                _sync_kind_delta(conn, "evidence", ev_docs)
                _sync_kind_delta(conn, "claim", clm_docs)
                _write_index_meta(
                    conn,
                    built_at=built_at,
                    sources_count=sources_count,
                    evidence_count=evidence_count,
                    claims_count=claims_count,
                    fingerprint=fingerprint,
                    shas=shas,
                    file_stats=file_stats,
                )
                conn.execute("INSERT INTO docs_fts(docs_fts) VALUES('rebuild');")
                conn.execute("INSERT INTO docs_trigram(docs_trigram) VALUES('rebuild');")
                _create_triggers(conn)
            conn.execute("COMMIT;")
        except BaseException:
            if conn.in_transaction:
                with contextlib.suppress(sqlite3.Error):
                    conn.execute("ROLLBACK;")
            raise

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    db_size = int(target.stat().st_size) if target.is_file() else 0
    return IndexBuildStats(
        db_path=str(target),
        schema_version=INDEX_SCHEMA_VERSION,
        built_at=built_at,
        sources_count=sources_count,
        evidence_count=evidence_count,
        claims_count=claims_count,
        total_docs=total_docs,
        db_size_bytes=db_size,
        elapsed_ms=elapsed_ms,
        fts5_threshold_exceeded=total_docs > FTS5_AUTO_THRESHOLD,
        semantic_threshold_exceeded=total_docs > SEMANTIC_OPTIN_THRESHOLD,
        recommended_backend=_recommended_backend(total_docs),
        fingerprint_sha256=fingerprint,
        sync_mode="full",
        inserted_docs=total_docs,
        updated_docs=0,
        deleted_docs=0,
        unchanged_docs=0,
    )


def _upgrade_legacy_in_place(ws: Workspace, *, t0: float) -> IndexBuildStats:
    """Upgrade a legacy pre-v2.3 index DB in-place while preserving ``docs_vec*`` tables."""
    return _rebuild_in_place_wal(ws, t0=t0)


def sync_index(ws: Workspace) -> IndexBuildStats:
    """Incrementally synchronize ``.research/index.db`` via per-record ``content_sha256`` deltas.

    - Unchanged canonical stores ``(size_bytes, mtime_ns)`` short-circuit in ``< 0.5 ms``.
    - Changed stores diff per-record ``content_sha256`` inside one WAL transaction, updating
      only inserted/updated/deleted rows and preserving sibling ``docs_vec`` / ``docs_vec_meta``.
    - Malformed canonical files fail BEFORE any SQLite mutation occurs.
    """
    t0 = time.perf_counter()
    ws.research_dir.mkdir(parents=True, exist_ok=True)
    target = index_db_path(ws)

    with workspace_file_lock(target, timeout_sec=10.0):
        if not target.is_file():
            return _full_build_atomic(ws, t0=t0)

        file_stats = _stat_canonical_files(ws)
        cur_stat_json = _encode_file_stats(file_stats)
        paths = _canonical_store_paths(ws)

        try:
            conn = _connect_sqlite(target, enable_wal=False)
        except sqlite3.DatabaseError as exc:
            if not _is_sqlite_corruption_error(exc):
                raise
            return _full_build_atomic(ws, t0=t0)

        needs_legacy_upgrade = False
        needs_corrupt_rebuild = False
        try:
            tables = {
                str(r[0])
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            if "index_meta" not in tables:
                meta: dict[str, str] = {}
            else:
                meta = {
                    str(k): str(v)
                    for k, v in conn.execute("SELECT key, value FROM index_meta").fetchall()
                }
        except sqlite3.DatabaseError as exc:
            if not _is_sqlite_corruption_error(exc):
                conn.close()
                raise
            needs_corrupt_rebuild = True
            meta = {}
            tables = set()

        if needs_corrupt_rebuild:
            conn.close()
            return _full_build_atomic(ws, t0=t0)

        has_v3 = (
            meta.get("schema_version") == INDEX_SCHEMA_VERSION
            and meta.get("fts_layout_version") == _FTS_LAYOUT_VERSION
            and _REQUIRED_V3_TABLES <= tables
        )
        if not has_v3:
            needs_legacy_upgrade = True

        if needs_legacy_upgrade:
            conn.close()
            try:
                return _upgrade_legacy_in_place(ws, t0=t0)
            except sqlite3.DatabaseError as exc:
                if not _is_sqlite_corruption_error(exc):
                    raise
                return _full_build_atomic(ws, t0=t0)

        try:
            # Ultra-fast no-op path when all canonical store (exists, size_bytes, mtime_ns) match.
            if meta.get("source_files_stat_json") == cur_stat_json:
                sources_count = _safe_int(meta.get("sources_count")) or 0
                evidence_count = _safe_int(meta.get("evidence_count")) or 0
                claims_count = _safe_int(meta.get("claims_count")) or 0
                total_docs = sources_count + evidence_count + claims_count
                elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
                db_size = int(target.stat().st_size) if target.is_file() else 0
                return IndexBuildStats(
                    db_path=str(target),
                    schema_version=INDEX_SCHEMA_VERSION,
                    built_at=meta.get("built_at") or utc_now_iso(),
                    sources_count=sources_count,
                    evidence_count=evidence_count,
                    claims_count=claims_count,
                    total_docs=total_docs,
                    db_size_bytes=db_size,
                    elapsed_ms=elapsed_ms,
                    fts5_threshold_exceeded=total_docs > FTS5_AUTO_THRESHOLD,
                    semantic_threshold_exceeded=total_docs > SEMANTIC_OPTIN_THRESHOLD,
                    recommended_backend=_recommended_backend(total_docs),
                    fingerprint_sha256=meta.get("fingerprint_sha256") or "",
                    sync_mode="noop",
                    inserted_docs=0,
                    updated_docs=0,
                    deleted_docs=0,
                    unchanged_docs=total_docs,
                )

            prev_stats = _decode_file_stats(meta.get("source_files_stat_json"))
            shas: dict[str, str] = {}
            dirty_stores: set[str] = set()
            for name in ("catalog", "evidence", "claims"):
                stored_sha = meta.get(f"{name}_sha256")
                if prev_stats.get(name) == file_stats[name] and stored_sha:
                    shas[name] = stored_sha
                else:
                    cur_sha = _hash_store_file(paths[name])
                    shas[name] = cur_sha
                    if cur_sha != stored_sha:
                        dirty_stores.add(name)

            fingerprint = _compute_fingerprint(shas["catalog"], shas["evidence"], shas["claims"])

            # Parse ONLY dirty stores BEFORE starting any SQLite write transaction so malformed
            # canonical JSON/JSONL fails cleanly with zero mutation to .research/index.db.
            raw_sources: list[dict[str, Any]] | None = (
                _load_raw_sources(ws) if "catalog" in dirty_stores else None
            )
            raw_evidence: list[dict[str, Any]] | None = (
                _load_raw_evidence(ws) if "evidence" in dirty_stores else None
            )
            raw_claims: list[dict[str, Any]] | None = (
                _load_raw_claims(ws) if "claims" in dirty_stores else None
            )

            sources_count = _safe_int(meta.get("sources_count")) or 0
            evidence_count = _safe_int(meta.get("evidence_count")) or 0
            claims_count = _safe_int(meta.get("claims_count")) or 0
            built_at = utc_now_iso()

            inserted_total = 0
            updated_total = 0
            deleted_total = 0
            unchanged_total = 0

            jm_row = conn.execute("PRAGMA journal_mode;").fetchone()
            if jm_row is None or str(jm_row[0]).lower() != "wal":
                conn.execute("PRAGMA journal_mode = WAL;")
            conn.execute("PRAGMA synchronous = NORMAL;")

            if not dirty_stores:
                # Mtime-only change (identical SHA-256): refresh stat & mtime metadata only.
                with conn:
                    _write_index_meta(
                        conn,
                        built_at=built_at,
                        sources_count=sources_count,
                        evidence_count=evidence_count,
                        claims_count=claims_count,
                        fingerprint=fingerprint,
                        shas=shas,
                        file_stats=file_stats,
                    )
                unchanged_total = sources_count + evidence_count + claims_count
                sync_mode: SyncMode = "noop"
            else:
                src_prepared = (
                    _prepare_source_docs(raw_sources) if raw_sources is not None else None
                )
                if raw_evidence is not None:
                    if src_prepared is not None:
                        excluded_sids = {
                            doc.record_id for doc in src_prepared.values() if doc.is_excluded
                        }
                    else:
                        excluded_sids = _load_excluded_source_ids_from_db(conn)
                    ev_prepared = _prepare_evidence_docs(raw_evidence, excluded_sids)
                else:
                    ev_prepared = None
                clm_prepared = _prepare_claim_docs(raw_claims) if raw_claims is not None else None

                with conn:
                    if src_prepared is not None:
                        ins, upd, dlt, unc = _sync_kind_delta(conn, "source", src_prepared)
                        inserted_total += ins
                        updated_total += upd
                        deleted_total += dlt
                        unchanged_total += unc
                        sources_count = len(src_prepared)
                    else:
                        unchanged_total += sources_count

                    if ev_prepared is not None:
                        ins, upd, dlt, unc = _sync_kind_delta(conn, "evidence", ev_prepared)
                        inserted_total += ins
                        updated_total += upd
                        deleted_total += dlt
                        unchanged_total += unc
                        evidence_count = len(ev_prepared)
                    else:
                        unchanged_total += evidence_count

                    if src_prepared is not None:
                        _sync_evidence_exclusion_from_sources(conn)

                    if clm_prepared is not None:
                        ins, upd, dlt, unc = _sync_kind_delta(conn, "claim", clm_prepared)
                        inserted_total += ins
                        updated_total += upd
                        deleted_total += dlt
                        unchanged_total += unc
                        claims_count = len(clm_prepared)
                    else:
                        unchanged_total += claims_count

                    _write_index_meta(
                        conn,
                        built_at=built_at,
                        sources_count=sources_count,
                        evidence_count=evidence_count,
                        claims_count=claims_count,
                        fingerprint=fingerprint,
                        shas=shas,
                        file_stats=file_stats,
                    )

                    changed_rows = inserted_total + updated_total + deleted_total
                    total_after = sources_count + evidence_count + claims_count
                    if changed_rows > 0:
                        if total_after > 0 and (changed_rows / total_after) > 0.20:
                            conn.execute("INSERT INTO docs_fts(docs_fts) VALUES('optimize');")
                            conn.execute(
                                "INSERT INTO docs_trigram(docs_trigram) VALUES('optimize');"
                            )
                        elif changed_rows >= 8:
                            conn.execute(
                                "INSERT INTO docs_fts(docs_fts, rank) VALUES('merge', 16);"
                            )
                sync_mode = "incremental"
        finally:
            conn.close()

        total_docs = sources_count + evidence_count + claims_count
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        db_size = int(target.stat().st_size) if target.is_file() else 0
        return IndexBuildStats(
            db_path=str(target),
            schema_version=INDEX_SCHEMA_VERSION,
            built_at=built_at,
            sources_count=sources_count,
            evidence_count=evidence_count,
            claims_count=claims_count,
            total_docs=total_docs,
            db_size_bytes=db_size,
            elapsed_ms=elapsed_ms,
            fts5_threshold_exceeded=total_docs > FTS5_AUTO_THRESHOLD,
            semantic_threshold_exceeded=total_docs > SEMANTIC_OPTIN_THRESHOLD,
            recommended_backend=_recommended_backend(total_docs),
            fingerprint_sha256=fingerprint,
            sync_mode=sync_mode,
            inserted_docs=inserted_total,
            updated_docs=updated_total,
            deleted_docs=deleted_total,
            unchanged_docs=unchanged_total,
        )


def rebuild_index(ws: Workspace, *, force: bool = False) -> IndexBuildStats:
    """Synchronize or forcibly rebuild ``.research/index.db``.

    By default (``force=False``), performs an incremental WAL delta sync preserving
    ``docs_vec`` and ``docs_vec_meta`` tables. Pass ``force=True`` to perform a full rebuild:
    existing valid SQLite databases are rebuilt in-place inside one ``BEGIN IMMEDIATE`` WAL
    transaction (keeping concurrent WAL readers crash-free), falling back cleanly to atomic
    temp-file replacement only when the DB is absent or corrupt.
    """
    if not force:
        return sync_index(ws)
    t0 = time.perf_counter()
    ws.research_dir.mkdir(parents=True, exist_ok=True)
    target = index_db_path(ws)
    with workspace_file_lock(target, timeout_sec=10.0):
        if target.is_file():
            try:
                return _rebuild_in_place_wal(ws, t0=t0)
            except sqlite3.DatabaseError as exc:
                if not _is_sqlite_corruption_error(exc):
                    raise
                return _full_build_atomic(ws, t0=t0)
        return _full_build_atomic(ws, t0=t0)


def is_index_fresh_fast(ws: Workspace) -> tuple[bool, int]:
    """Check index freshness via ``(size_bytes, mtime_ns)`` + ``index_meta`` in ``< 0.5 ms``.

    Returns ``(is_fresh, indexed_total_docs)``.
    """
    db_path = index_db_path(ws)
    if not db_path.is_file():
        return False, 0
    cur_stat_json = _encode_file_stats(_stat_canonical_files(ws))
    try:
        with contextlib.closing(_connect_sqlite(db_path, enable_wal=False)) as conn:
            rows = conn.execute(
                "SELECT key, value FROM index_meta "
                "WHERE key IN ("
                "'schema_version', 'fts_layout_version', 'source_files_stat_json', 'total_docs'"
                ")"
            ).fetchall()
    except sqlite3.DatabaseError:
        return False, 0
    meta = {str(k): str(v) for k, v in rows}
    if (
        meta.get("schema_version") == INDEX_SCHEMA_VERSION
        and meta.get("fts_layout_version") == _FTS_LAYOUT_VERSION
        and meta.get("source_files_stat_json") == cur_stat_json
    ):
        return True, _safe_int(meta.get("total_docs")) or 0
    return False, 0


def _conn_is_fresh(conn: sqlite3.Connection, ws: Workspace) -> bool:
    cur_stat_json = _encode_file_stats(_stat_canonical_files(ws))
    try:
        rows = conn.execute(
            "SELECT key, value FROM index_meta "
            "WHERE key IN ('schema_version', 'fts_layout_version', 'source_files_stat_json')"
        ).fetchall()
    except sqlite3.DatabaseError:
        return False
    meta = {str(k): str(v) for k, v in rows}
    return (
        meta.get("schema_version") == INDEX_SCHEMA_VERSION
        and meta.get("fts_layout_version") == _FTS_LAYOUT_VERSION
        and meta.get("source_files_stat_json") == cur_stat_json
    )


def _build_fts5_match_expr(term_pairs: Sequence[tuple[str, str]]) -> str:
    """Build dual-column exact/folded + TR/EN stemmed FTS5 match expression without double-count."""
    clauses: list[str] = []
    for folded_tok, stem_tok in term_pairs:
        sub: list[str] = []
        if len(folded_tok) >= 4:
            sub.append(f'{{title_folded body_folded}} : "{folded_tok}"*')
        else:
            sub.append(f'{{title_folded body_folded}} : "{folded_tok}"')
        if len(stem_tok) >= 4:
            sub.append(f'{{title_stem body_stem}} : "{stem_tok}"*')
        elif len(stem_tok) == 3:
            sub.append(f'{{title_stem body_stem}} : "{stem_tok}"')
        clauses.append("(" + " OR ".join(sub) + ")")
    return " OR ".join(clauses)


def _build_trigram_match_expr(term_pairs: Sequence[tuple[str, str]]) -> str | None:
    tri_terms: list[str] = []
    seen: set[str] = set()
    for folded_tok, stem_tok in term_pairs:
        if len(folded_tok) >= 3 and folded_tok not in seen:
            seen.add(folded_tok)
            tri_terms.append(folded_tok)
        if len(stem_tok) >= 4 and stem_tok not in seen:
            seen.add(stem_tok)
            tri_terms.append(stem_tok)
    if not tri_terms:
        return None
    return " OR ".join(f'"{t}"' for t in tri_terms)


def _find_matched_terms(
    term_pairs: Sequence[tuple[str, str]],
    title_folded: str,
    body_folded: str,
    title_stem: str = "",
    body_stem: str = "",
    *,
    trigram_mode: bool = False,
) -> list[str]:
    haystack_folded = set(tokenize_tr(f"{title_folded} {body_folded}"))
    haystack_stems = (
        set(tokenize_tr(f"{title_stem} {body_stem}")) if (title_stem or body_stem) else set()
    )
    joined_folded = f"{title_folded} {body_folded}" if trigram_mode else ""

    matched: list[str] = []
    for qterm, qstem in term_pairs:
        if qterm in haystack_folded:
            matched.append(qterm)
        elif len(qterm) >= 4 and any(tok.startswith(qterm) for tok in haystack_folded):
            matched.append(qterm)
        elif qstem in haystack_stems:
            matched.append(qterm)
        elif len(qstem) >= 4 and any(tok.startswith(qstem) for tok in haystack_stems):
            matched.append(qterm)
        elif trigram_mode and (
            (len(qterm) >= 3 and qterm in joined_folded)
            or (len(qstem) >= 4 and qstem in joined_folded)
        ):
            matched.append(qterm)
    return sorted(matched)


def _normalize_kind_hits(
    pairs: list[tuple[SearchHit, float]],
    *,
    query_term_count: int = 1,
) -> list[SearchHit]:
    """Normalize BM25 scores within one kind via coverage-gated saturation (no rank-1 pinning).

    Avoids min-max rank-1 inflation (where a lone weak 1-term match in one kind is pinned
    to ``1.0`` and beats strong multi-term matches in another kind) while keeping normalized
    scores strictly inside ``(0.0, 1.0]``.
    """
    if not pairs:
        return []
    q_denom = max(1, int(query_term_count))
    normalized: list[SearchHit] = []
    for rank, (hit, raw) in enumerate(pairs, start=1):
        tau = _KIND_BM25_TAU.get(hit.kind, 5.0)
        boost = _KIND_SCORE_BOOST.get(hit.kind, 1.0)
        sat = raw / (raw + tau) if raw > 0.0 else 0.0
        rr = 11.0 / (10.0 + float(rank))
        cov = min(1.0, len(hit.matched_terms) / q_denom) if hit.matched_terms else 0.25
        cov_gate = 0.35 + 0.65 * cov
        norm_score = round((0.65 * sat + 0.35 * rr) * cov_gate * boost, 6)
        normalized.append(hit.model_copy(update={"score": norm_score}))
    return normalized


def _run_search_sql(
    conn: sqlite3.Connection,
    *,
    fts_table: Literal["docs_fts", "docs_trigram"],
    match_expr: str,
    bm25_weights: tuple[float, ...],
    target_kinds: tuple[SearchKind, ...] | None,
    tier_val: str | None,
    source_id_val: str | None,
    limit: int,
    include_excluded: bool,
    term_pairs: Sequence[tuple[str, str]],
) -> list[tuple[SearchHit, float]]:
    """Run a single-pass SQLite FTS5 or trigram query honoring all filters."""
    w_args = ", ".join(str(w) for w in bm25_weights)
    params: list[Any] = [match_expr]
    where_clauses: list[str] = [f"{fts_table} MATCH ?"]

    if target_kinds is not None:
        if len(target_kinds) == 1:
            where_clauses.append("c.kind = ?")
            params.append(target_kinds[0])
        else:
            k_ph = ", ".join("?" for _ in target_kinds)
            where_clauses.append(f"c.kind IN ({k_ph})")
            params.extend(target_kinds)
    if not include_excluded:
        where_clauses.append("c.is_excluded = 0")
    if tier_val is not None:
        where_clauses.append("c.evidence_tier = ?")
        params.append(tier_val)
    if source_id_val is not None:
        where_clauses.append("c.source_id = ?")
        params.append(source_id_val)

    where_sql = " AND ".join(where_clauses)
    base_select = f"""
        SELECT
            c.kind,
            c.record_id,
            c.source_id,
            c.evidence_tier,
            COALESCE(sm.title, em.title, cm.title, c.title) AS display_title,
            COALESCE(sm.snippet, em.snippet, cm.snippet, '') AS snippet,
            c.title_folded,
            c.body_folded,
            c.title_stem,
            c.body_stem,
            bm25({fts_table}, {w_args}) AS rank
        FROM {fts_table}
        INNER JOIN docs_content c ON c.doc_rowid = {fts_table}.rowid
        LEFT JOIN sources_meta sm ON c.kind = 'source' AND c.record_id = sm.record_id
        LEFT JOIN evidence_meta em ON c.kind = 'evidence' AND c.record_id = em.record_id
        LEFT JOIN claims_meta cm ON c.kind = 'claim' AND c.record_id = cm.record_id
        WHERE {where_sql}
    """

    single_kind_mode = target_kinds is not None and len(target_kinds) == 1
    if single_kind_mode:
        sql = f"{base_select} ORDER BY rank ASC, c.record_id ASC LIMIT ?"
        params.append(int(limit))
    else:
        # Single-pass CTE + ROW_NUMBER keeps top-`limit` hits per kind with ONE FTS5 scan!
        sql = f"""
            WITH matched AS ({base_select}),
            ranked AS (
                SELECT
                    *,
                    ROW_NUMBER() OVER (
                        PARTITION BY kind ORDER BY rank ASC, record_id ASC
                    ) AS kind_rank
                FROM matched
            )
            SELECT
                kind, record_id, source_id, evidence_tier, display_title, snippet,
                title_folded, body_folded, title_stem, body_stem, rank
            FROM ranked
            WHERE kind_rank <= ?
            ORDER BY kind ASC, kind_rank ASC
        """
        params.append(int(limit))

    rows = conn.execute(sql, params).fetchall()
    trigram_mode = fts_table == "docs_trigram"
    results: list[tuple[SearchHit, float]] = []
    for (
        row_kind,
        record_id,
        row_source_id,
        ev_tier,
        title,
        snippet,
        title_folded,
        body_folded,
        title_stem,
        body_stem,
        raw_rank,
    ) in rows:
        positive_score = max(0.0, -float(raw_rank))
        rounded = round(positive_score, 8) if positive_score < 1e-4 else round(positive_score, 6)
        hit_kind: SearchKind = row_kind
        results.append(
            (
                SearchHit(
                    kind=hit_kind,
                    record_id=str(record_id),
                    score=rounded,
                    title=str(title),
                    snippet=str(snippet),
                    source_id=str(row_source_id) if row_source_id is not None else None,
                    evidence_tier=str(ev_tier) if ev_tier is not None else None,
                    matched_terms=_find_matched_terms(
                        term_pairs,
                        str(title_folded),
                        str(body_folded),
                        str(title_stem),
                        str(body_stem),
                        trigram_mode=trigram_mode,
                    ),
                ),
                positive_score,
            )
        )
    return results


def query_fts(
    ws: Workspace,
    query: str,
    *,
    kind: IndexKind = "all",
    evidence_tier: EvidenceTier | str | None = None,
    source_id: str | None = None,
    kinds: Sequence[SearchKind] | set[SearchKind] | None = None,
    limit: int = 20,
    auto_rebuild: bool = True,
    include_excluded: bool = False,
) -> list[SearchHit]:
    """Run a bilingual Turkish/English FTS5 BM25 query with trigram fallback & SQL filters.

    - Automatically performs a ``< 0.5 ms`` ``(size_bytes, mtime_ns)`` freshness check when
      ``auto_rebuild=True`` and runs incremental ``sync_index`` if canonical stores changed.
    - Queries both folded exact columns (higher BM25F weight) and ``stem_tr_en`` columns,
      falling back to ``docs_trigram`` on zero hits for terms ``>= 3`` chars.
    - Excludes ``UNVERIFIED_BLOCKED``, ``RETRACTED_BLOCKED``, and ``screened_out`` sources
      (plus their linked evidence) fail-closed by default (``include_excluded=False``).
    """
    if kind not in _VALID_KINDS:
        raise ValueError(
            f"Unsupported index query kind {kind!r}; expected one of {sorted(_VALID_KINDS)}."
        )

    target_kinds: tuple[SearchKind, ...] | None
    if kinds is not None:
        cleaned_kinds: list[SearchKind] = []
        for k in kinds:
            if k not in _VALID_SINGLE_KINDS:
                raise ValueError(
                    f"Unsupported index query kind {k!r}; "
                    f"expected subset of {sorted(_VALID_SINGLE_KINDS)}."
                )
            if k not in cleaned_kinds:
                cleaned_kinds.append(k)
        if not cleaned_kinds:
            return []
        target_kinds = None if len(cleaned_kinds) == 3 else tuple(cleaned_kinds)
    elif kind == "all":
        target_kinds = None
    else:
        target_kinds = (kind,)

    term_pairs = extract_query_term_pairs(query)
    if not term_pairs or limit <= 0:
        return []

    db_path = index_db_path(ws)
    if not db_path.is_file():
        if auto_rebuild:
            sync_index(ws)
        else:
            raise FileNotFoundError(
                f"Derived index not found at {db_path}; run 'ri index rebuild' first."
            )

    tier_val: str | None = None
    if evidence_tier is not None:
        tier_val = (
            evidence_tier.value
            if isinstance(evidence_tier, EvidenceTier)
            else str(evidence_tier).strip()
        ) or None

    source_id_val: str | None = source_id.strip() if isinstance(source_id, str) else None
    if not source_id_val:
        source_id_val = None

    match_expr = _build_fts5_match_expr(term_pairs)

    conn = _connect_sqlite(db_path, enable_wal=False)
    try:
        if auto_rebuild and not _conn_is_fresh(conn, ws):
            conn.close()
            sync_index(ws)
            conn = _connect_sqlite(db_path, enable_wal=False)

        pairs = _run_search_sql(
            conn,
            fts_table="docs_fts",
            match_expr=match_expr,
            bm25_weights=_BM25_WEIGHTS,
            target_kinds=target_kinds,
            tier_val=tier_val,
            source_id_val=source_id_val,
            limit=int(limit),
            include_excluded=include_excluded,
            term_pairs=term_pairs,
        )

        # Zero-hit fallback via FTS5 trigram index (honoring all filters & exclusion!)
        if not pairs:
            tri_expr = _build_trigram_match_expr(term_pairs)
            if tri_expr is not None:
                pairs = _run_search_sql(
                    conn,
                    fts_table="docs_trigram",
                    match_expr=tri_expr,
                    bm25_weights=_TRIGRAM_BM25_WEIGHTS,
                    target_kinds=target_kinds,
                    tier_val=tier_val,
                    source_id_val=source_id_val,
                    limit=int(limit),
                    include_excluded=include_excluded,
                    term_pairs=term_pairs,
                )
    finally:
        conn.close()

    if target_kinds is not None and len(target_kinds) == 1:
        return [hit for hit, _ in pairs]

    grouped: dict[SearchKind, list[tuple[SearchHit, float]]] = {
        "evidence": [],
        "claim": [],
        "source": [],
    }
    for hit, raw in pairs:
        grouped[hit.kind].append((hit, raw))

    merged: list[SearchHit] = []
    for sub_kind in ("evidence", "claim", "source"):
        sub_pairs = grouped[sub_kind]
        if sub_pairs:
            merged.extend(_normalize_kind_hits(sub_pairs, query_term_count=len(term_pairs)))

    merged.sort(
        key=lambda h: (
            -h.score,
            _KIND_MERGE_PRIORITY.get(h.kind, 9),
            h.record_id,
        )
    )
    return merged[: int(limit)]


def _safe_int(value: str | None) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except ValueError:
        return None


def _count_catalog_sources_fast(
    ws: Workspace,
    *,
    meta: dict[str, str],
    catalog_sha: str,
) -> int:
    if not ws.catalog_path.is_file():
        return 0
    if meta.get("catalog_sha256") == catalog_sha:
        cached = _safe_int(meta.get("sources_count"))
        if cached is not None:
            return cached
    try:
        raw = read_json(ws.catalog_path)
        if isinstance(raw, dict) and isinstance(raw.get("sources"), list):
            return len(raw["sources"])
    except (ValueError, OSError):
        pass
    return len(ws.load_catalog().sources)


def index_status(ws: Workspace) -> IndexStatus:
    """Inspect canonical counts, scale thresholds, and ``.research/index.db`` staleness."""
    db_path = index_db_path(ws)
    file_states, canonical_fp = _snapshot_canonical_files(ws)
    evidence_count = ws.count_evidence()
    claims_count = ws.count_claims()

    if not db_path.is_file():
        sources_count = _count_catalog_sources_fast(
            ws, meta={}, catalog_sha=file_states["catalog"].sha256
        )
        total_docs = sources_count + evidence_count + claims_count
        return IndexStatus(
            db_path=str(db_path),
            exists=False,
            is_stale=True,
            stale_reasons=["index_missing"],
            sources_count=sources_count,
            evidence_count=evidence_count,
            claims_count=claims_count,
            total_docs=total_docs,
            fts5_threshold_exceeded=total_docs > FTS5_AUTO_THRESHOLD,
            semantic_threshold_exceeded=total_docs > SEMANTIC_OPTIN_THRESHOLD,
            recommended_backend=_recommended_backend(total_docs),
            canonical_fingerprint_sha256=canonical_fp,
            canonical_files=file_states,
        )

    db_size = int(db_path.stat().st_size)
    meta: dict[str, str] = {}
    stale_reasons: list[str] = []

    try:
        with contextlib.closing(_connect_sqlite(db_path, enable_wal=False)) as conn:
            rows = conn.execute("SELECT key, value FROM index_meta").fetchall()
            meta = {str(k): str(v) for k, v in rows}
    except sqlite3.DatabaseError as exc:
        sources_count = _count_catalog_sources_fast(
            ws, meta={}, catalog_sha=file_states["catalog"].sha256
        )
        total_docs = sources_count + evidence_count + claims_count
        return IndexStatus(
            db_path=str(db_path),
            exists=True,
            is_stale=True,
            stale_reasons=[f"index_unreadable: {exc}"],
            db_size_bytes=db_size,
            sources_count=sources_count,
            evidence_count=evidence_count,
            claims_count=claims_count,
            total_docs=total_docs,
            fts5_threshold_exceeded=total_docs > FTS5_AUTO_THRESHOLD,
            semantic_threshold_exceeded=total_docs > SEMANTIC_OPTIN_THRESHOLD,
            recommended_backend=_recommended_backend(total_docs),
            canonical_fingerprint_sha256=canonical_fp,
            canonical_files=file_states,
        )

    sources_count = _count_catalog_sources_fast(
        ws, meta=meta, catalog_sha=file_states["catalog"].sha256
    )
    total_docs = sources_count + evidence_count + claims_count
    fts5_exceeded = total_docs > FTS5_AUTO_THRESHOLD
    semantic_exceeded = total_docs > SEMANTIC_OPTIN_THRESHOLD
    recommended = _recommended_backend(total_docs)

    schema_version = meta.get("schema_version")
    indexed_fp = meta.get("fingerprint_sha256")
    if schema_version != INDEX_SCHEMA_VERSION:
        stale_reasons.append(
            f"schema_version_mismatch (index={schema_version!r}, expected={INDEX_SCHEMA_VERSION!r})"
        )
    if meta.get("fts_layout_version") != _FTS_LAYOUT_VERSION:
        stale_reasons.append("fts_layout_upgrade_needed")

    for name in ("catalog", "evidence", "claims"):
        cur = file_states[name]
        stored_sha = meta.get(f"{name}_sha256")
        stored_mtime = meta.get(f"{name}_mtime_ns")
        cur_mtime = "" if cur.mtime_ns is None else str(cur.mtime_ns)
        if stored_sha != cur.sha256:
            stale_reasons.append(f"{name}_hash_changed")
        elif stored_mtime != cur_mtime:
            stale_reasons.append(f"{name}_mtime_changed")

    if indexed_fp != canonical_fp and not any(r.endswith("_hash_changed") for r in stale_reasons):
        stale_reasons.append("fingerprint_mismatch")

    return IndexStatus(
        db_path=str(db_path),
        exists=True,
        is_stale=bool(stale_reasons),
        stale_reasons=stale_reasons,
        schema_version=schema_version,
        built_at=meta.get("built_at"),
        db_size_bytes=db_size,
        sources_count=sources_count,
        evidence_count=evidence_count,
        claims_count=claims_count,
        total_docs=total_docs,
        indexed_sources_count=_safe_int(meta.get("sources_count")),
        indexed_evidence_count=_safe_int(meta.get("evidence_count")),
        indexed_claims_count=_safe_int(meta.get("claims_count")),
        indexed_total_docs=_safe_int(meta.get("total_docs")),
        fts5_threshold_exceeded=fts5_exceeded,
        semantic_threshold_exceeded=semantic_exceeded,
        recommended_backend=recommended,
        canonical_fingerprint_sha256=canonical_fp,
        indexed_fingerprint_sha256=indexed_fp,
        canonical_files=file_states,
    )
