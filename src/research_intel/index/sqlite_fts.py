"""Disposable SQLite + FTS5 derived index with Turkish İ/i/I/ı shadow folding (ADR-008).

Uses Python stdlib ``sqlite3`` exclusively (zero external DB dependencies) and writes
to the git-ignored ``.research/index.db`` file via atomic temp-file swap.
"""

from __future__ import annotations

import contextlib
import os
import sqlite3
import tempfile
import time
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from research_intel.core.io_utils import atomic_replace, read_jsonl, sha256_bytes, sha256_file
from research_intel.core.text import fold_tr
from research_intel.core.workspace import Workspace
from research_intel.knowledge.search_mem import SearchHit, SearchKind, tokenize_tr
from research_intel.knowledge.store import load_claims, load_evidence
from research_intel.schemas.catalog import SourceRecord
from research_intel.schemas.claims import ClaimRecord
from research_intel.schemas.common import EvidenceTier, utc_now_iso
from research_intel.schemas.evidence import EvidenceUnit

IndexKind = Literal["all", "source", "evidence", "claim"]
RecommendedBackend = Literal["in_memory", "sqlite_fts5", "sqlite_vec_hybrid"]

INDEX_SCHEMA_VERSION = "2.0.0"
FTS5_AUTO_THRESHOLD = 500
SEMANTIC_OPTIN_THRESHOLD = 2000

_EMPTY_SHA256 = sha256_bytes(b"")
_VALID_KINDS: frozenset[str] = frozenset({"all", "source", "evidence", "claim"})

# Column weights for docs_fts:
# (kind, record_id, source_id, title, title_folded, body, body_folded)
_BM25_WEIGHTS = (0.0, 0.0, 0.0, 0.0, 2.5, 0.0, 1.0)
SQLITE_BUSY_TIMEOUT_MS = 5000

_EXCLUDED_SOURCE_TIERS: tuple[str, ...] = ("UNVERIFIED_BLOCKED", "RETRACTED_BLOCKED")
_EXCLUDED_LIFECYCLE_STATUSES: tuple[str, ...] = (
    "screened_out",
    "blocked_unverified",
    "blocked_retracted",
    "excluded_pre_screening",
)
_KIND_MERGE_PRIORITY: dict[str, int] = {"evidence": 0, "claim": 1, "source": 2}


def _connect_sqlite(db_path: Path | str) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), timeout=SQLITE_BUSY_TIMEOUT_MS / 1000.0)
    conn.execute(f"PRAGMA busy_timeout = {SQLITE_BUSY_TIMEOUT_MS};")
    return conn


class IndexBuildStats(BaseModel):
    """Summary metrics produced by ``rebuild_index``."""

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


def index_db_path(ws: Workspace) -> Path:
    """Return the path to the git-ignored disposable index database ``.research/index.db``."""
    return ws.research_dir / "index.db"


def _truncate(text: str, max_len: int = 220) -> str:
    compact = " ".join(text.split())
    if len(compact) <= max_len:
        return compact
    return compact[: max_len - 1].rstrip() + "…"


def _format_authors(src: SourceRecord) -> str:
    if not src.csl.author:
        return ""
    names: list[str] = []
    for author in src.csl.author:
        if author.literal:
            names.append(author.literal)
        else:
            parts = [p for p in (author.family, author.given) if p]
            if parts:
                names.append(" ".join(parts))
    return ", ".join(names)


def _extract_year(src: SourceRecord) -> int | None:
    if src.csl.issued and src.csl.issued.date_parts and src.csl.issued.date_parts[0]:
        try:
            return int(src.csl.issued.date_parts[0][0])
        except (TypeError, ValueError):
            return None
    return None


def _recommended_backend(total_docs: int) -> RecommendedBackend:
    if total_docs > SEMANTIC_OPTIN_THRESHOLD:
        return "sqlite_vec_hybrid"
    if total_docs > FTS5_AUTO_THRESHOLD:
        return "sqlite_fts5"
    return "in_memory"


def _snapshot_canonical_files(ws: Workspace) -> tuple[dict[str, CanonicalFileState], str]:
    targets = {
        "catalog": ws.catalog_path,
        "evidence": ws.evidence_path,
        "claims": ws.claims_path,
    }
    states: dict[str, CanonicalFileState] = {}
    parts: list[str] = []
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
        parts.append(f"{name}:{digest}")

    fingerprint = sha256_bytes("|".join(parts).encode("utf-8"))
    return states, fingerprint


def _init_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE index_meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );

        CREATE TABLE sources_meta (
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
        );
        CREATE INDEX idx_sources_meta_tier ON sources_meta(evidence_tier);
        CREATE INDEX idx_sources_meta_doi ON sources_meta(doi);

        CREATE TABLE evidence_meta (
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
        );
        CREATE INDEX idx_evidence_meta_tier ON evidence_meta(evidence_tier);
        CREATE INDEX idx_evidence_meta_source ON evidence_meta(source_id);

        CREATE TABLE claims_meta (
            record_id TEXT PRIMARY KEY,
            modality TEXT NOT NULL,
            strongest_evidence_tier TEXT NOT NULL,
            entailment_status TEXT NOT NULL,
            question_id TEXT,
            linked_evidence_ids TEXT NOT NULL,
            title TEXT NOT NULL,
            snippet TEXT NOT NULL
        );
        CREATE INDEX idx_claims_meta_tier ON claims_meta(strongest_evidence_tier);

        CREATE VIRTUAL TABLE docs_fts USING fts5(
            kind UNINDEXED,
            record_id UNINDEXED,
            source_id UNINDEXED,
            title,
            title_folded,
            body,
            body_folded,
            tokenize = 'unicode61 remove_diacritics 2'
        );
        """
    )


def _populate_sources(conn: sqlite3.Connection, sources: list[SourceRecord]) -> None:
    meta_rows: list[tuple[Any, ...]] = []
    fts_rows: list[tuple[Any, ...]] = []

    for src in sorted(sources, key=lambda s: s.source_id):
        authors = _format_authors(src)
        year = _extract_year(src)
        year_str = str(year) if year is not None else ""
        doi = src.identifiers.doi or src.csl.DOI or ""
        title = src.csl.title
        title_text = " ".join(
            p
            for p in (src.source_id, src.citekey, title, authors, year_str, doi, " ".join(src.tags))
            if p
        )
        body_text = " ".join(
            p for p in (src.csl.container_title or "", src.csl.abstract or "") if p
        )
        snippet_raw = src.csl.abstract or f"{authors} ({year_str}) {src.csl.container_title or ''}"
        snippet = _truncate(snippet_raw)

        title_folded = fold_tr(title_text, ascii_fold=True)
        body_folded = fold_tr(body_text, ascii_fold=True)

        meta_rows.append(
            (
                src.source_id,
                src.citekey,
                doi or None,
                title,
                fold_tr(title, ascii_fold=True),
                authors,
                year,
                src.csl.type,
                src.csl.container_title,
                src.evidence_tier.value,
                src.verification.status.value,
                src.verification.retraction_status,
                src.verification.vor_status,
                src.lifecycle_status,
                snippet,
            )
        )
        fts_rows.append(
            (
                "source",
                src.source_id,
                src.source_id,
                title_text,
                title_folded,
                body_text,
                body_folded,
            )
        )

    if meta_rows:
        conn.executemany(
            """
            INSERT INTO sources_meta (
                record_id, citekey, doi, title, title_folded, authors, year, doc_type,
                container_title, evidence_tier, verification_status, retraction_status,
                vor_status, lifecycle_status, snippet
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            meta_rows,
        )
        conn.executemany(
            """
            INSERT INTO docs_fts (
                kind, record_id, source_id, title, title_folded, body, body_folded
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            fts_rows,
        )


def _populate_evidence(conn: sqlite3.Connection, evidence: list[EvidenceUnit]) -> None:
    meta_rows: list[tuple[Any, ...]] = []
    fts_rows: list[tuple[Any, ...]] = []

    for ev in sorted(evidence, key=lambda e: e.evidence_id):
        struct_text = " ".join(
            f"{k} {v}" for k, v in sorted(ev.structured_values.items()) if v is not None
        )
        display_title = f"[{ev.kind}] {ev.source_id}"
        title_text = f"{ev.evidence_id} {ev.source_id} {ev.kind} {ev.verbatim_quote}"
        body_parts = (ev.surrounding_context or "", struct_text, ev.anchor.section_path or "")
        body_text = " ".join(p for p in body_parts if p)
        snippet = _truncate(ev.verbatim_quote)

        meta_rows.append(
            (
                ev.evidence_id,
                ev.source_id,
                ev.kind,
                ev.evidence_tier.value,
                ev.anchor.anchor_status,
                1 if ev.anchor_verified else 0,
                ev.anchor.page_no,
                ev.anchor.section_path,
                ev.data_origin,
                display_title,
                snippet,
            )
        )
        fts_rows.append(
            (
                "evidence",
                ev.evidence_id,
                ev.source_id,
                title_text,
                fold_tr(title_text, ascii_fold=True),
                body_text,
                fold_tr(body_text, ascii_fold=True),
            )
        )

    if meta_rows:
        conn.executemany(
            """
            INSERT INTO evidence_meta (
                record_id, source_id, kind, evidence_tier, anchor_status, anchor_verified,
                page_no, section_path, data_origin, title, snippet
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            meta_rows,
        )
        conn.executemany(
            """
            INSERT INTO docs_fts (
                kind, record_id, source_id, title, title_folded, body, body_folded
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            fts_rows,
        )


def _populate_claims(conn: sqlite3.Connection, claims: list[ClaimRecord]) -> None:
    meta_rows: list[tuple[Any, ...]] = []
    fts_rows: list[tuple[Any, ...]] = []

    for clm in sorted(claims, key=lambda c: c.claim_id):
        ev_ids = [link.evidence_id for link in clm.evidence_links]
        ev_ids_str = " ".join(ev_ids)
        display_title = f"[{clm.modality}] {clm.claim_id}"
        title_text = f"{clm.claim_id} {clm.modality} {clm.statement}"
        body_text = " ".join(
            p for p in (*clm.scope_caveats, ev_ids_str, clm.entailment.rationale or "") if p
        )
        snippet = _truncate(clm.statement)

        meta_rows.append(
            (
                clm.claim_id,
                clm.modality,
                clm.strongest_evidence_tier.value,
                clm.entailment.status.value,
                clm.question_id,
                ",".join(ev_ids),
                display_title,
                snippet,
            )
        )
        fts_rows.append(
            (
                "claim",
                clm.claim_id,
                None,
                title_text,
                fold_tr(title_text, ascii_fold=True),
                body_text,
                fold_tr(body_text, ascii_fold=True),
            )
        )

    if meta_rows:
        conn.executemany(
            """
            INSERT INTO claims_meta (
                record_id, modality, strongest_evidence_tier, entailment_status,
                question_id, linked_evidence_ids, title, snippet
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            meta_rows,
        )
        conn.executemany(
            """
            INSERT INTO docs_fts (
                kind, record_id, source_id, title, title_folded, body, body_folded
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            fts_rows,
        )


def _cleanup_sqlite_sidecars(path: Path) -> None:
    for suffix in ("", "-journal", "-wal", "-shm"):
        Path(f"{path}{suffix}").unlink(missing_ok=True)


def rebuild_index(ws: Workspace) -> IndexBuildStats:
    """Deterministically rebuild ``.research/index.db`` via atomic temp-file swap."""
    t0 = time.perf_counter()
    ws.research_dir.mkdir(parents=True, exist_ok=True)
    target = index_db_path(ws)

    file_states, fingerprint = _snapshot_canonical_files(ws)
    catalog = ws.load_catalog()
    evidence = load_evidence(ws)
    claims = load_claims(ws)

    sources_count = len(catalog.sources)
    evidence_count = len(evidence)
    claims_count = len(claims)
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
        with contextlib.closing(_connect_sqlite(tmp_path)) as conn:
            conn.execute("PRAGMA journal_mode = DELETE;")
            conn.execute("PRAGMA synchronous = OFF;")
            _init_schema(conn)
            with conn:
                _populate_sources(conn, catalog.sources)
                _populate_evidence(conn, evidence)
                _populate_claims(conn, claims)

                meta_entries = [
                    ("schema_version", INDEX_SCHEMA_VERSION),
                    ("built_at", built_at),
                    ("sources_count", str(sources_count)),
                    ("evidence_count", str(evidence_count)),
                    ("claims_count", str(claims_count)),
                    ("total_docs", str(total_docs)),
                    ("fingerprint_sha256", fingerprint),
                    ("catalog_sha256", file_states["catalog"].sha256),
                    ("evidence_sha256", file_states["evidence"].sha256),
                    ("claims_sha256", file_states["claims"].sha256),
                    (
                        "catalog_mtime_ns",
                        ""
                        if file_states["catalog"].mtime_ns is None
                        else str(file_states["catalog"].mtime_ns),
                    ),
                    (
                        "evidence_mtime_ns",
                        ""
                        if file_states["evidence"].mtime_ns is None
                        else str(file_states["evidence"].mtime_ns),
                    ),
                    (
                        "claims_mtime_ns",
                        ""
                        if file_states["claims"].mtime_ns is None
                        else str(file_states["claims"].mtime_ns),
                    ),
                ]
                conn.executemany(
                    "INSERT INTO index_meta (key, value) VALUES (?, ?)",
                    meta_entries,
                )
            conn.execute("INSERT INTO docs_fts(docs_fts) VALUES('optimize');")
            conn.commit()

        # Remove stale WAL/SHM sidecars of the target DB before atomic swap
        for sidecar_suffix in ("-wal", "-shm"):
            Path(f"{target}{sidecar_suffix}").unlink(missing_ok=True)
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
    )


def _build_fts5_match_expr(terms: list[str]) -> str:
    clauses: list[str] = []
    for term in terms:
        if len(term) >= 4:
            # Exact term boosted alongside prefix match for Turkish agglutinative suffixes
            clauses.append(f'("{term}" OR {term}*)')
        else:
            clauses.append(f'"{term}"')
    joined = " OR ".join(clauses)
    return f"{{title_folded body_folded}} : ({joined})"


def _find_matched_terms(terms: list[str], title_folded: str, body_folded: str) -> list[str]:
    haystack_tokens = set(tokenize_tr(f"{title_folded} {body_folded}"))
    matched: list[str] = []
    for qterm in terms:
        if qterm in haystack_tokens:
            matched.append(qterm)
        elif len(qterm) >= 4 and any(tok.startswith(qterm) for tok in haystack_tokens):
            matched.append(qterm)
    return sorted(matched)


def _query_single_kind(
    conn: sqlite3.Connection,
    single_kind: Literal["source", "evidence", "claim"],
    *,
    match_expr: str,
    tier_val: str | None,
    limit: int,
    include_excluded: bool,
    terms: list[str],
) -> list[tuple[SearchHit, float]]:
    """Query one entity kind and return ``(SearchHit, raw_positive_bm25)`` pairs."""
    w_args = ", ".join(str(w) for w in _BM25_WEIGHTS)
    params: list[Any] = [match_expr]
    tier_placeholders = ", ".join("?" for _ in _EXCLUDED_SOURCE_TIERS)
    lc_placeholders = ", ".join("?" for _ in _EXCLUDED_LIFECYCLE_STATUSES)

    if single_kind == "source":
        sql = f"""
            SELECT
                'source' AS kind,
                sm.record_id,
                sm.record_id AS source_id,
                sm.evidence_tier,
                sm.title,
                sm.snippet,
                d.title_folded,
                d.body_folded,
                bm25(docs_fts, {w_args}) AS rank
            FROM docs_fts d
            INNER JOIN sources_meta sm
                ON d.kind = 'source' AND d.record_id = sm.record_id
            WHERE docs_fts MATCH ?
        """
        if not include_excluded:
            sql += (
                f" AND sm.evidence_tier NOT IN ({tier_placeholders})"
                f" AND sm.lifecycle_status NOT IN ({lc_placeholders})"
            )
            params.extend(_EXCLUDED_SOURCE_TIERS)
            params.extend(_EXCLUDED_LIFECYCLE_STATUSES)
        if tier_val is not None:
            sql += " AND sm.evidence_tier = ?"
            params.append(tier_val)
    elif single_kind == "evidence":
        sql = f"""
            SELECT
                'evidence' AS kind,
                em.record_id,
                em.source_id,
                em.evidence_tier,
                em.title,
                em.snippet,
                d.title_folded,
                d.body_folded,
                bm25(docs_fts, {w_args}) AS rank
            FROM docs_fts d
            INNER JOIN evidence_meta em
                ON d.kind = 'evidence' AND d.record_id = em.record_id
            LEFT JOIN sources_meta em_sm
                ON em.source_id = em_sm.record_id
            WHERE docs_fts MATCH ?
        """
        if not include_excluded:
            sql += (
                f" AND (em_sm.record_id IS NULL OR ("
                f"em_sm.evidence_tier NOT IN ({tier_placeholders})"
                f" AND em_sm.lifecycle_status NOT IN ({lc_placeholders})))"
            )
            params.extend(_EXCLUDED_SOURCE_TIERS)
            params.extend(_EXCLUDED_LIFECYCLE_STATUSES)
        if tier_val is not None:
            sql += " AND em.evidence_tier = ?"
            params.append(tier_val)
    else:
        sql = f"""
            SELECT
                'claim' AS kind,
                cm.record_id,
                NULL AS source_id,
                cm.strongest_evidence_tier AS evidence_tier,
                cm.title,
                cm.snippet,
                d.title_folded,
                d.body_folded,
                bm25(docs_fts, {w_args}) AS rank
            FROM docs_fts d
            INNER JOIN claims_meta cm
                ON d.kind = 'claim' AND d.record_id = cm.record_id
            WHERE docs_fts MATCH ?
        """
        if tier_val is not None:
            sql += " AND cm.strongest_evidence_tier = ?"
            params.append(tier_val)

    sql += " ORDER BY rank ASC, d.record_id ASC LIMIT ?"
    params.append(int(limit))
    rows = conn.execute(sql, params).fetchall()

    results: list[tuple[SearchHit, float]] = []
    for (
        row_kind,
        record_id,
        source_id,
        ev_tier,
        title,
        snippet,
        title_folded,
        body_folded,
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
                    source_id=str(source_id) if source_id is not None else None,
                    evidence_tier=str(ev_tier) if ev_tier is not None else None,
                    matched_terms=_find_matched_terms(terms, str(title_folded), str(body_folded)),
                ),
                positive_score,
            )
        )
    return results


def _normalize_kind_hits(pairs: list[tuple[SearchHit, float]]) -> list[SearchHit]:
    """Normalize raw BM25 scores within one kind into ``(0, 1.0]`` via min-max + reciprocal rank."""
    if not pairs:
        return []
    raw_scores = [raw for _, raw in pairs]
    max_s = max(raw_scores)
    min_s = min(raw_scores)
    span = max_s - min_s
    normalized: list[SearchHit] = []
    for rank, (hit, raw) in enumerate(pairs, start=1):
        mm = (raw - min_s) / span if span > 1e-12 else 1.0
        rr = 11.0 / (10.0 + float(rank))
        norm_score = round(0.5 * mm + 0.5 * rr, 6)
        normalized.append(hit.model_copy(update={"score": norm_score}))
    return normalized


def query_fts(
    ws: Workspace,
    query: str,
    *,
    kind: IndexKind = "all",
    evidence_tier: EvidenceTier | str | None = None,
    limit: int = 20,
    auto_rebuild: bool = True,
    include_excluded: bool = False,
) -> list[SearchHit]:
    """Run a Turkish-folded FTS5 BM25 query with SQL JOIN metadata filtering.

    By default (``include_excluded=False``), ``UNVERIFIED_BLOCKED``, ``RETRACTED_BLOCKED``,
    and ``screened_out`` catalog sources are excluded. When ``kind='all'``, BM25 scores are
    normalized per entity kind so long catalog abstracts never drown out verified evidence.
    """
    if kind not in _VALID_KINDS:
        raise ValueError(
            f"Unsupported index query kind {kind!r}; expected one of {sorted(_VALID_KINDS)}."
        )

    terms = list(dict.fromkeys(tokenize_tr(query)))
    if not terms or limit <= 0:
        return []

    db_path = index_db_path(ws)
    if not db_path.is_file():
        if auto_rebuild:
            rebuild_index(ws)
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
        )
        if not tier_val:
            tier_val = None

    match_expr = _build_fts5_match_expr(terms)

    with contextlib.closing(_connect_sqlite(db_path)) as conn:
        if kind != "all":
            single_pairs = _query_single_kind(
                conn,
                kind,
                match_expr=match_expr,
                tier_val=tier_val,
                limit=int(limit),
                include_excluded=include_excluded,
                terms=terms,
            )
            return [hit for hit, _ in single_pairs]

        merged: list[SearchHit] = []
        for sub_kind in ("evidence", "claim", "source"):
            sub_pairs = _query_single_kind(
                conn,
                sub_kind,
                match_expr=match_expr,
                tier_val=tier_val,
                limit=int(limit),
                include_excluded=include_excluded,
                terms=terms,
            )
            merged.extend(_normalize_kind_hits(sub_pairs))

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


def index_status(ws: Workspace) -> IndexStatus:
    """Inspect canonical counts, scale thresholds, and `.research/index.db` staleness."""
    db_path = index_db_path(ws)
    file_states, canonical_fp = _snapshot_canonical_files(ws)

    catalog = ws.load_catalog()
    sources_count = len(catalog.sources)
    evidence_count = len(read_jsonl(ws.evidence_path))
    claims_count = len(read_jsonl(ws.claims_path))
    total_docs = sources_count + evidence_count + claims_count

    fts5_exceeded = total_docs > FTS5_AUTO_THRESHOLD
    semantic_exceeded = total_docs > SEMANTIC_OPTIN_THRESHOLD
    recommended = _recommended_backend(total_docs)

    if not db_path.is_file():
        return IndexStatus(
            db_path=str(db_path),
            exists=False,
            is_stale=True,
            stale_reasons=["index_missing"],
            sources_count=sources_count,
            evidence_count=evidence_count,
            claims_count=claims_count,
            total_docs=total_docs,
            fts5_threshold_exceeded=fts5_exceeded,
            semantic_threshold_exceeded=semantic_exceeded,
            recommended_backend=recommended,
            canonical_fingerprint_sha256=canonical_fp,
            canonical_files=file_states,
        )

    db_size = int(db_path.stat().st_size)
    meta: dict[str, str] = {}
    stale_reasons: list[str] = []

    try:
        with contextlib.closing(_connect_sqlite(db_path)) as conn:
            rows = conn.execute("SELECT key, value FROM index_meta").fetchall()
            meta = {str(k): str(v) for k, v in rows}
    except sqlite3.DatabaseError as exc:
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
            fts5_threshold_exceeded=fts5_exceeded,
            semantic_threshold_exceeded=semantic_exceeded,
            recommended_backend=recommended,
            canonical_fingerprint_sha256=canonical_fp,
            canonical_files=file_states,
        )

    schema_version = meta.get("schema_version")
    indexed_fp = meta.get("fingerprint_sha256")
    if schema_version != INDEX_SCHEMA_VERSION:
        stale_reasons.append(
            f"schema_version_mismatch (index={schema_version!r}, expected={INDEX_SCHEMA_VERSION!r})"
        )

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
