"""Discovery orchestrator: multi-provider search, deduplication, snowballing, and local import.

Implements ADR-010 (Zero-Key Day-1 discovery + graceful OpenAlex degradation) and ADR-009
(L3_METADATA_CITED local BibTeX/RIS/JSON metadata import for YÖK theses, books, paywalls).
"""

from __future__ import annotations

import json
import re
import secrets
import unicodedata
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from research_intel.core.io_utils import (
    append_jsonl_locked,
    read_text_utf8,
    safe_load_yaml,
    sha256_bytes,
)
from research_intel.core.provenance import record_event
from research_intel.core.security import redact_secrets
from research_intel.core.text import normalize_doi
from research_intel.core.workspace import Workspace
from research_intel.discovery import arxiv, crossref, europe_pmc, openalex
from research_intel.discovery.dedup import (
    GrayZonePair,
    append_dedup_log,
    deduplicate_records,
    evaluate_pair,
    make_dedup_log_entry,
    match_records_against_catalog,
    merge_provider_records_monotonic,
    merge_source_records_monotonic,
    write_gray_zone_packet,
)
from research_intel.discovery.http_client import (
    AcademicHttpClient,
    ProviderRecord,
    clean_doi_for_schema,
    clean_openalex_id,
    clean_pmcid,
    clean_pmid,
    get_openalex_api_key,
    make_citekey,
    make_source_id,
    provider_record_to_source_record,
    split_author_name,
)
from research_intel.schemas.catalog import (
    AttestationReason,
    AuthoritySource,
    CslAuthor,
    CslIssued,
    CslItem,
    CslType,
    SourceFiles,
    SourceIdentifiers,
    SourceRecord,
    SourceVerification,
    UserAttestation,
)
from research_intel.schemas.common import CliMessage, EvidenceTier, VerificationStatus

SUPPORTED_PROVIDERS: tuple[str, ...] = ("openalex", "crossref", "europe_pmc", "arxiv")
ZERO_KEY_PROVIDERS: tuple[str, ...] = ("crossref", "europe_pmc", "arxiv")
SnowballDirection = Literal["both", "cited_by", "references"]


@dataclass
class DiscoverySearchResult:
    """Structured result of ``search_literature``."""

    query: str
    candidates: list[SourceRecord] = field(default_factory=list)
    providers_queried: list[str] = field(default_factory=list)
    providers_succeeded: list[str] = field(default_factory=list)
    saved_count: int = 0
    limit_truncated_count: int = 0
    warnings: list[CliMessage] = field(default_factory=list)
    telemetry: dict[str, Any] = field(default_factory=dict)
    provenance_event_id: str | None = None


@dataclass
class SnowballResult:
    """Structured result of citation graph snowballing."""

    seed_source_id: str
    direction: SnowballDirection
    candidates: list[SourceRecord] = field(default_factory=list)
    cited_by_count: int = 0
    references_count: int = 0
    saved_count: int = 0
    limit_truncated_count: int = 0
    warnings: list[CliMessage] = field(default_factory=list)
    telemetry: dict[str, Any] = field(default_factory=dict)
    provenance_event_id: str | None = None


@dataclass
class ImportResult:
    """Structured result of local BibTeX/RIS/JSON metadata import (``L3_METADATA_CITED``)."""

    detected_format: str
    imported: list[SourceRecord] = field(default_factory=list)
    warnings: list[CliMessage] = field(default_factory=list)
    provenance_event_id: str | None = None
    merged_count: int = 0
    gray_zone_count: int = 0


def _append_search_log_entry(
    ws: Workspace,
    *,
    tool_name: str,
    branch: Literal["database_register", "other_methods"],
    source_kind: Literal["api_search", "snowball", "local_import", "manual"],
    query: str | None,
    providers: Sequence[str],
    raw_count: int,
    dedup_count: int,
    saved_count: int,
    saved: bool,
    limit_truncated_count: int = 0,
    per_provider_counts: dict[str, int] | None = None,
    source_ids: Sequence[str] = (),
    parameters_sha256: str | None = None,
    provenance_event_id: str | None = None,
    notes: str | None = None,
) -> None:
    """Append a structured ``SearchLogEntry`` to ``sources/search_log.jsonl``."""
    from research_intel.schemas.screening import SearchLogEntry

    stamp = datetime.now(UTC).strftime("%Y%m%d%H%M%S")
    safe_raw = max(0, int(raw_count))
    safe_dedup = min(max(0, int(dedup_count)), safe_raw)
    safe_saved = min(max(0, int(saved_count)), safe_dedup)
    safe_trunc = max(0, int(limit_truncated_count))
    entry = SearchLogEntry(
        search_id=f"srch-{stamp}-{secrets.token_hex(4)}",
        tool_name=tool_name,
        branch=branch,
        source_kind=source_kind,
        query=redact_secrets(query)[:2000] if query else None,
        providers=list(providers),
        raw_count=safe_raw,
        dedup_count=safe_dedup,
        saved_count=safe_saved,
        limit_truncated_count=safe_trunc,
        saved=bool(saved),
        per_provider_counts={k: max(0, int(v)) for k, v in (per_provider_counts or {}).items()},
        source_ids=list(source_ids),
        parameters_sha256=parameters_sha256,
        provenance_event_id=provenance_event_id,
        notes=redact_secrets(notes)[:500] if notes else None,
    )
    append_jsonl_locked(ws.sources_dir / "search_log.jsonl", entry)


def _workspace_mailto(ws: Workspace | None) -> str | None:
    if ws is None:
        return crossref.resolve_crossref_mailto(None)
    try:
        cfg = ws.load_config()
        ws_mailto = cfg.pack_config.get("crossref_mailto")
        if isinstance(ws_mailto, str) and ws_mailto.strip():
            return ws_mailto.strip()
    except (FileNotFoundError, ValueError):
        pass
    return crossref.resolve_crossref_mailto(None)


def _merge_provider_records(primary: ProviderRecord, secondary: ProviderRecord) -> ProviderRecord:
    """Merge complementary metadata from a duplicate candidate into ``primary`` monotonically."""
    merged = merge_provider_records_monotonic([primary, secondary])
    for attr in (
        "provider",
        "title",
        "year",
        "authors",
        "venue",
        "csl_type",
        "volume",
        "issue",
        "page",
        "doi",
        "isbn",
        "url",
        "language",
        "abstract",
        "openalex_id",
        "pmid",
        "pmcid",
        "arxiv_id",
        "oa_pdf_url",
        "content_license",
        "jats_xml_available",
        "jats_xml_url",
        "is_preprint",
        "vor_status",
        "vor_doi",
        "preprint_dois",
        "peer_reviewed",
        "retraction_status",
        "retraction_reason",
        "referenced_dois",
        "referenced_openalex_ids",
        "cited_by_count",
    ):
        setattr(primary, attr, getattr(merged, attr))
    return primary


def _interleave_provider_records(
    provider_lists: Sequence[list[ProviderRecord]],
) -> list[ProviderRecord]:
    """Round-robin interleave ranked hits across providers before ``--limit`` slicing."""
    interleaved: list[ProviderRecord] = []
    max_len = max((len(lst) for lst in provider_lists), default=0)
    for rank in range(max_len):
        for lst in provider_lists:
            if rank < len(lst):
                interleaved.append(lst[rank])
    return interleaved


def _deduplicate_provider_records_detailed(
    records: list[ProviderRecord],
    *,
    existing_citekeys: set[str] | None = None,
    operation: Literal["search", "snowball"] = "search",
) -> tuple[
    list[tuple[SourceRecord, list[AuthoritySource]]],
    list[dict[str, Any]],
    list[GrayZonePair],
    int,
]:
    """Run O(N log N) ASySD dedup over provider hits, returning pairs, log entries & gray-zone."""
    if not records:
        return [], [], [], 0

    run = deduplicate_records(records)
    citekeys = set(existing_citekeys or set())
    result: list[tuple[SourceRecord, list[AuthoritySource]]] = []
    dedup_log_entries: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for cluster in run.clusters:
        members = [records[idx] for idx in cluster.member_indices]
        merged_rec = merge_provider_records_monotonic(members)
        raw_hits: list[AuthoritySource] = [m.provider for m in members]
        providers_seen: list[AuthoritySource] = []
        for prov in raw_hits:
            if prov not in providers_seen:
                providers_seen.append(prov)

        sr = provider_record_to_source_record(merged_rec, existing_citekeys=citekeys)
        if sr.source_id in seen_ids:
            sr.source_id = make_source_id(
                explicit_id=f"{sr.source_id}-{len(seen_ids) + 1}",
            )
        seen_ids.add(sr.source_id)
        sr.verification.sources_consulted = providers_seen
        result.append((sr, raw_hits))

        if len(members) > 1:
            dup_labels = [
                f"{m.provider}:{m.doi or m.arxiv_id or m.openalex_id or idx}"
                for idx, m in zip(cluster.member_indices[1:], members[1:], strict=False)
            ]
            dedup_log_entries.append(
                make_dedup_log_entry(
                    operation=operation,
                    cluster_id=cluster.cluster_id,
                    decision="auto_merge",
                    canonical_source_id=sr.source_id,
                    duplicate_source_ids=dup_labels,
                    match_rule=cluster.match_rule,
                    score=cluster.min_score,
                    providers=providers_seen,
                )
            )

    for gz in run.gray_zone_pairs:
        dedup_log_entries.append(
            make_dedup_log_entry(
                operation=operation,
                cluster_id=f"gz-{gz.left_index}-{gz.right_index}",
                decision="gray_zone",
                canonical_source_id=gz.left_label,
                duplicate_source_ids=[gz.right_label],
                match_rule=gz.match_rule,
                score=gz.score,
                adjudicated_by="pending_human_review",
            )
        )

    return result, dedup_log_entries, run.gray_zone_pairs, run.vetoed_count


def _deduplicate_provider_records_with_hits(
    records: list[ProviderRecord],
    *,
    existing_citekeys: set[str] | None = None,
) -> list[tuple[SourceRecord, list[AuthoritySource]]]:
    """Deduplicate multi-provider candidates via O(N log N) ASySD preserving hit provenance."""
    pairs, _, _, _ = _deduplicate_provider_records_detailed(
        records,
        existing_citekeys=existing_citekeys,
    )
    return pairs


def deduplicate_provider_records(
    records: list[ProviderRecord],
    *,
    existing_citekeys: set[str] | None = None,
) -> list[SourceRecord]:
    """Deduplicate multi-provider candidates via ASySD 6-key blocking and hard vetoes."""
    return [
        sr
        for sr, _ in _deduplicate_provider_records_with_hits(
            records,
            existing_citekeys=existing_citekeys,
        )
    ]


def _normalize_providers(providers: Sequence[str] | None) -> tuple[list[str], list[CliMessage]]:
    warnings: list[CliMessage] = []
    if not providers:
        if get_openalex_api_key() is not None:
            return list(SUPPORTED_PROVIDERS), warnings
        warnings.append(
            CliMessage(
                code="OPENALEX_KEYLESS_FALLBACK",
                message=(
                    "OPENALEX_API_KEY is not set; using Zero-Key Day-1 providers "
                    "(crossref, europe_pmc, arxiv) for works search."
                ),
                remediation=(
                    "Set OPENALEX_API_KEY to enable high-quota OpenAlex works search "
                    "(sent only via Authorization: Bearer header)."
                ),
            )
        )
        return list(ZERO_KEY_PROVIDERS), warnings

    normalized: list[str] = []
    for raw in providers:
        name = raw.strip().lower().replace("-", "_")
        if name in {"epmc", "europepmc"}:
            name = "europe_pmc"
        if name not in SUPPORTED_PROVIDERS:
            warnings.append(
                CliMessage(
                    code="UNKNOWN_PROVIDER",
                    message=f"Ignoring unknown discovery provider {raw!r}.",
                )
            )
            continue
        if name not in normalized:
            normalized.append(name)
    return normalized, warnings


def _save_candidates_to_catalog_locked(
    ws: Workspace,
    candidates: Sequence[SourceRecord],
) -> tuple[int, list[dict[str, Any]]]:
    """Save new candidates under catalog lock without overwriting existing richer records."""
    saved_count = 0
    dedup_entries: list[dict[str, Any]] = []
    with ws.update_catalog() as catalog:
        matches, _ = match_records_against_catalog(catalog.sources, list(candidates))
        for idx, cand in enumerate(candidates):
            if idx in matches:
                ex_idx, ev = matches[idx]
                existing = catalog.sources[ex_idx]
                dedup_entries.append(
                    make_dedup_log_entry(
                        operation="search",
                        cluster_id=f"cat-{existing.source_id}",
                        decision="auto_merge",
                        canonical_source_id=existing.source_id,
                        duplicate_source_ids=[cand.source_id],
                        match_rule=ev.match_rule,
                        score=ev.score,
                        providers=cand.verification.sources_consulted,
                    )
                )
                continue
            existing_direct = (
                catalog.get_by_doi(cand.identifiers.doi)
                if cand.identifiers.doi
                else catalog.get_by_id(cand.source_id)
            )
            if existing_direct is not None:
                continue
            catalog.upsert(cand)
            saved_count += 1
    return saved_count, dedup_entries


def search_literature(
    ws: Workspace | None,
    query: str,
    *,
    providers: Sequence[str] | None = None,
    limit: int = 20,
    save: bool = False,
    http: AcademicHttpClient | None = None,
    allow_keyless_fallback: bool = True,
    max_workers: int = 4,
) -> DiscoverySearchResult:
    """Search academic providers concurrently with deterministic round-robin ASySD deduplication."""
    cleaned_query = query.strip()
    if not cleaned_query:
        raise ValueError("Search query must not be empty.")

    selected, warnings = _normalize_providers(providers)
    mailto = _workspace_mailto(ws)
    cache_dir = ws.cache_dir if ws is not None else None
    own_http = http is None
    client = http or AcademicHttpClient(cache_dir=cache_dir)
    effective_workers = max(1, int(max_workers))

    provider_record_lists: list[list[ProviderRecord]] = []
    providers_queried: list[str] = []
    providers_succeeded: list[str] = []
    provider_hits: dict[str, int] = {}

    def _fetch_provider(prov: str) -> tuple[str, bool, list[ProviderRecord], str | None]:
        if prov == "openalex":
            recs, res = openalex.search_works(client, cleaned_query, limit=limit, per_page=100)
        elif prov == "crossref":
            recs, res = crossref.search_works(client, cleaned_query, limit=limit, mailto=mailto)
        elif prov == "europe_pmc":
            recs, res = europe_pmc.search_works(client, cleaned_query, limit=limit)
        elif prov == "arxiv":
            recs, res = arxiv.search_works(client, cleaned_query, limit=limit)
        else:
            return prov, False, [], f"Unsupported provider {prov!r}"
        if res.ok:
            return prov, True, list(recs), None
        return prov, False, [], (res.error_message or "request failed")

    def _run_batch(
        prov_batch: Sequence[str],
    ) -> list[tuple[str, bool, list[ProviderRecord], str | None]]:
        to_run = [p for p in prov_batch if p not in providers_queried]
        if not to_run:
            return []
        if effective_workers <= 1 or len(to_run) <= 1:
            return [_fetch_provider(p) for p in to_run]
        worker_count = min(effective_workers, len(to_run))
        with ThreadPoolExecutor(max_workers=worker_count) as pool:
            futures = [pool.submit(_fetch_provider, p) for p in to_run]
            # Collect strictly in submission order so round-robin merge & tie-breaking are exact
            return [fut.result() for fut in futures]

    def _apply_batch_results(
        outcomes: Sequence[tuple[str, bool, list[ProviderRecord], str | None]],
    ) -> dict[str, bool]:
        status_map: dict[str, bool] = {}
        for prov, ok, recs, err_msg in outcomes:
            providers_queried.append(prov)
            status_map[prov] = ok
            if ok:
                providers_succeeded.append(prov)
                provider_hits[prov] = len(recs)
                provider_record_lists.append(recs)
            else:
                warnings.append(
                    CliMessage(
                        code="PROVIDER_DEGRADED",
                        message=redact_secrets(
                            f"Provider '{prov}' unavailable ({err_msg or 'request failed'}); "
                            "continuing with remaining providers."
                        ),
                    )
                )
                provider_hits[prov] = 0
        return status_map

    try:
        initial_outcomes = _run_batch(list(selected))
        initial_status = _apply_batch_results(initial_outcomes)

        # Graceful keyless degradation when explicit OpenAlex search fails without a key
        if (
            "openalex" in initial_status
            and not initial_status["openalex"]
            and get_openalex_api_key() is None
            and allow_keyless_fallback
        ):
            warnings.append(
                CliMessage(
                    code="OPENALEX_KEYLESS_DEGRADED",
                    message=(
                        "Keyless OpenAlex search failed; falling back to Zero-Key Day-1 "
                        "providers (crossref, europe_pmc, arxiv)."
                    ),
                )
            )
            fallbacks = [fb for fb in ZERO_KEY_PROVIDERS if fb not in providers_queried]
            if fallbacks:
                selected.extend(fallbacks)
                _apply_batch_results(_run_batch(fallbacks))

        existing_citekeys: set[str] = set()
        if ws is not None:
            existing_citekeys = {s.citekey for s in ws.load_catalog().sources}

        interleaved_records = _interleave_provider_records(provider_record_lists)
        (
            deduped_with_hits,
            dedup_log_entries,
            gray_zone_pairs,
            vetoed_count,
        ) = _deduplicate_provider_records_detailed(
            interleaved_records,
            existing_citekeys=existing_citekeys,
            operation="search",
        )
        kept_pairs = deduped_with_hits[:limit]
        candidates = [sr for sr, _ in kept_pairs]
        limit_truncated_count = max(0, len(deduped_with_hits) - len(kept_pairs))
        raw_fetched_count = len(interleaved_records)
        true_duplicates_count = max(0, raw_fetched_count - len(deduped_with_hits))

        saved_count = 0
        if save and ws is not None:
            saved_count, cat_dedup_entries = _save_candidates_to_catalog_locked(ws, candidates)
            dedup_log_entries.extend(cat_dedup_entries)

        gray_zone_packet_path: Path | None = None
        if ws is not None:
            if dedup_log_entries:
                append_dedup_log(ws, dedup_log_entries)
            if gray_zone_pairs:
                gray_zone_packet_path = write_gray_zone_packet(
                    ws,
                    gray_zone_pairs,
                    operation="search",
                )
                warnings.append(
                    CliMessage(
                        code="DEDUP_GRAY_ZONE_DETECTED",
                        message=(
                            f"Detected {len(gray_zone_pairs)} uncertain gray-zone duplicate "
                            "pair(s); preserved both records and wrote review packet under "
                            ".research/dedup/."
                        ),
                    )
                )

        prov_event_id: str | None = None
        if ws is not None:
            param_hash = sha256_bytes(
                json.dumps(
                    {
                        "query": cleaned_query,
                        "providers": providers_queried,
                        "limit": limit,
                    },
                    sort_keys=True,
                ).encode("utf-8")
            )
            safe_note = redact_secrets(
                f"Discovery search '{cleaned_query[:80]}' across {','.join(providers_queried)}: "
                f"{len(candidates)} unique candidates (saved={saved_count}, "
                f"truncated={limit_truncated_count})."
            )[:480]
            ev = record_event(
                ws,
                activity_type="api_discovery",
                tool_name="ri discover search",
                parameters_sha256=param_hash,
                generated_entity_ids=[c.source_id for c in candidates] if save else [],
                llm_involved=False,
                disclosure_category="none",
                human_verified=False,
                summary_note=safe_note,
            )
            prov_event_id = ev.prov_id
            _append_search_log_entry(
                ws,
                tool_name="ri discover search",
                branch="database_register",
                source_kind="api_search",
                query=cleaned_query,
                providers=providers_queried,
                raw_count=raw_fetched_count,
                dedup_count=len(candidates),
                saved_count=saved_count,
                limit_truncated_count=limit_truncated_count,
                saved=save,
                per_provider_counts=provider_hits,
                source_ids=[c.source_id for c in candidates] if save else [],
                parameters_sha256=param_hash,
                provenance_event_id=prov_event_id,
                notes=safe_note,
            )

        telemetry: dict[str, Any] = {
            "openalex": client.openalex_telemetry.to_dict(),
            "provider_hits": provider_hits,
            "raw_fetched_count": raw_fetched_count,
            "unique_pre_limit_count": len(deduped_with_hits),
            "true_duplicates_count": true_duplicates_count,
            "limit_truncated_count": limit_truncated_count,
            "providers_queried": providers_queried,
            "providers_succeeded": providers_succeeded,
            "max_workers": effective_workers,
            "dedup_vetoed_count": vetoed_count,
            "dedup_gray_zone_count": len(gray_zone_pairs),
            "dedup_gray_zone_packet": (
                str(gray_zone_packet_path.relative_to(ws.root).as_posix())
                if gray_zone_packet_path is not None and ws is not None
                else None
            ),
        }
        return DiscoverySearchResult(
            query=cleaned_query,
            candidates=candidates,
            providers_queried=providers_queried,
            providers_succeeded=providers_succeeded,
            saved_count=saved_count,
            limit_truncated_count=limit_truncated_count,
            warnings=warnings,
            telemetry=telemetry,
            provenance_event_id=prov_event_id,
        )
    finally:
        if own_http:
            client.close()


def snowball(
    ws: Workspace,
    source_id: str,
    *,
    direction: SnowballDirection = "both",
    limit: int = 25,
    save: bool = False,
    http: AcademicHttpClient | None = None,
    max_workers: int = 4,
) -> SnowballResult:
    """Perform citation snowballing (forward ``cited_by`` and/or backward ``references``)."""
    catalog = ws.load_catalog()
    seed = (
        catalog.get_by_id(source_id)
        or catalog.get_by_citekey(source_id)
        or catalog.get_by_doi(source_id)
    )
    if seed is None:
        raise KeyError(f"Source {source_id!r} not found in sources/catalog.json.")

    mailto = _workspace_mailto(ws)
    own_http = http is None
    client = http or AcademicHttpClient(cache_dir=ws.cache_dir)
    effective_workers = max(1, int(max_workers))
    warnings: list[CliMessage] = []
    cited_by_records: list[ProviderRecord] = []
    reference_records: list[ProviderRecord] = []

    try:
        seed_doi = normalize_doi(seed.identifiers.doi or seed.csl.DOI)
        oa_id = seed.identifiers.openalex_id
        oa_work: ProviderRecord | None = None

        if oa_id:
            oa_work, res = openalex.lookup_work_id(client, oa_id)
            if not res.ok:
                warnings.append(
                    CliMessage(
                        code="OPENALEX_LOOKUP_DEGRADED",
                        message=redact_secrets(
                            f"OpenAlex lookup failed for {oa_id}: {res.error_message}"
                        ),
                    )
                )
        elif seed_doi:
            oa_work, res = openalex.lookup_doi(client, seed_doi)
            if oa_work and oa_work.openalex_id:
                oa_id = oa_work.openalex_id
            elif not res.ok:
                warnings.append(
                    CliMessage(
                        code="OPENALEX_LOOKUP_DEGRADED",
                        message=redact_secrets(
                            f"OpenAlex DOI lookup failed for {seed_doi}: {res.error_message}"
                        ),
                    )
                )

        def _fetch_cited_by() -> tuple[list[ProviderRecord], list[CliMessage]]:
            out_recs: list[ProviderRecord] = []
            out_warns: list[CliMessage] = []
            if oa_id:
                recs, cb_res = openalex.get_cited_by(client, oa_id, limit=limit)
                if cb_res.ok:
                    out_recs.extend(recs)
                else:
                    out_warns.append(
                        CliMessage(
                            code="SNOWBALL_CITED_BY_FAILED",
                            message=redact_secrets(
                                f"OpenAlex cited_by failed for {oa_id}: {cb_res.error_message}"
                            ),
                        )
                    )
            else:
                out_warns.append(
                    CliMessage(
                        code="NO_OPENALEX_ID",
                        message=(
                            f"Cannot fetch forward citations (cited_by) for {seed.source_id} "
                            "without an OpenAlex ID or resolvable DOI."
                        ),
                    )
                )
            return out_recs, out_warns

        def _fetch_references() -> tuple[list[ProviderRecord], list[CliMessage]]:
            out_recs: list[ProviderRecord] = []
            out_warns: list[CliMessage] = []
            if oa_work and oa_work.referenced_openalex_ids:
                recs, ref_res = openalex.get_works_by_ids(
                    client,
                    oa_work.referenced_openalex_ids,
                    limit=limit,
                )
                if ref_res.ok:
                    out_recs.extend(recs)
                else:
                    out_warns.append(
                        CliMessage(
                            code="OPENALEX_REFERENCES_FAILED",
                            message=redact_secrets(
                                f"OpenAlex references fetch failed: {ref_res.error_message}"
                            ),
                        )
                    )
            if seed_doi and len(out_recs) < limit:
                cr_refs, cr_res = crossref.get_references(
                    client,
                    seed_doi,
                    limit=limit,
                    mailto=mailto,
                )
                if cr_res.ok:
                    out_recs.extend(cr_refs)
                elif not out_recs:
                    out_warns.append(
                        CliMessage(
                            code="CROSSREF_REFERENCES_FAILED",
                            message=redact_secrets(
                                f"Crossref references fetch failed for {seed_doi}: "
                                f"{cr_res.error_message}"
                            ),
                        )
                    )
            return out_recs, out_warns

        if direction == "both" and effective_workers > 1:
            with ThreadPoolExecutor(max_workers=min(effective_workers, 2)) as pool:
                fut_cb = pool.submit(_fetch_cited_by)
                fut_ref = pool.submit(_fetch_references)
                cb_recs, cb_warns = fut_cb.result()
                ref_recs, ref_warns = fut_ref.result()
            cited_by_records.extend(cb_recs)
            warnings.extend(cb_warns)
            reference_records.extend(ref_recs)
            warnings.extend(ref_warns)
        else:
            if direction in ("both", "cited_by"):
                cb_recs, cb_warns = _fetch_cited_by()
                cited_by_records.extend(cb_recs)
                warnings.extend(cb_warns)
            if direction in ("both", "references"):
                ref_recs, ref_warns = _fetch_references()
                reference_records.extend(ref_recs)
                warnings.extend(ref_warns)

        combined = cited_by_records + reference_records
        existing_citekeys = {s.citekey for s in catalog.sources}
        (
            deduped_pairs,
            dedup_log_entries,
            gray_zone_pairs,
            vetoed_count,
        ) = _deduplicate_provider_records_detailed(
            combined,
            existing_citekeys=existing_citekeys,
            operation="snowball",
        )

        # Exclude the seed source itself from snowballed candidates
        filtered_pairs: list[tuple[SourceRecord, list[AuthoritySource]]] = []
        for cand, hits in deduped_pairs:
            if cand.source_id == seed.source_id:
                continue
            if seed_doi and cand.identifiers.doi and cand.identifiers.doi == seed_doi:
                continue
            if oa_id and cand.identifiers.openalex_id and cand.identifiers.openalex_id == oa_id:
                continue
            filtered_pairs.append((cand, hits))
        kept_pairs = filtered_pairs[:limit]
        candidates = [sr for sr, _ in kept_pairs]
        limit_truncated_count = max(0, len(filtered_pairs) - len(kept_pairs))
        non_seed_raw_count = sum(len(hits) for _, hits in filtered_pairs)

        saved_count = 0
        if save:
            saved_count, cat_dedup_entries = _save_candidates_to_catalog_locked(ws, candidates)
            dedup_log_entries.extend(cat_dedup_entries)

        if dedup_log_entries:
            append_dedup_log(ws, dedup_log_entries)
        if gray_zone_pairs:
            write_gray_zone_packet(ws, gray_zone_pairs, operation="snowball")

        ev = record_event(
            ws,
            activity_type="api_discovery",
            tool_name="ri discover snowball",
            used_entity_ids=[seed.source_id],
            generated_entity_ids=[c.source_id for c in candidates] if save else [],
            was_derived_from=[seed.source_id],
            llm_involved=False,
            disclosure_category="none",
            human_verified=False,
            summary_note=(
                f"Snowball ({direction}) from {seed.source_id}: "
                f"{len(candidates)} candidates (cited_by={len(cited_by_records)}, "
                f"references={len(reference_records)}, saved={saved_count}, "
                f"truncated={limit_truncated_count})."
            )[:480],
        )
        _append_search_log_entry(
            ws,
            tool_name="ri discover snowball",
            branch="other_methods",
            source_kind="snowball",
            query=f"snowball:{direction}:{seed.source_id}",
            providers=["openalex", "crossref"],
            raw_count=non_seed_raw_count,
            dedup_count=len(candidates),
            saved_count=saved_count,
            limit_truncated_count=limit_truncated_count,
            saved=save,
            per_provider_counts={
                "cited_by": len(cited_by_records),
                "references": len(reference_records),
            },
            source_ids=[c.source_id for c in candidates] if save else [],
            provenance_event_id=ev.prov_id,
        )

        return SnowballResult(
            seed_source_id=seed.source_id,
            direction=direction,
            candidates=candidates,
            cited_by_count=len(cited_by_records),
            references_count=len(reference_records),
            saved_count=saved_count,
            limit_truncated_count=limit_truncated_count,
            warnings=warnings,
            telemetry={
                "openalex": client.openalex_telemetry.to_dict(),
                "max_workers": effective_workers,
                "dedup_vetoed_count": vetoed_count,
                "dedup_gray_zone_count": len(gray_zone_pairs),
            },
            provenance_event_id=ev.prov_id,
        )
    finally:
        if own_http:
            client.close()


# ---------------------------------------------------------------------------
# Local Metadata Importer (BibTeX / RIS / JSON -> L3_METADATA_CITED)
# ---------------------------------------------------------------------------

_BIBTEX_TYPE_MAP: dict[str, CslType] = {
    "article": "article-journal",
    "inproceedings": "paper-conference",
    "conference": "paper-conference",
    "proceedings": "paper-conference",
    "book": "book",
    "inbook": "chapter",
    "incollection": "chapter",
    "phdthesis": "thesis",
    "mastersthesis": "thesis",
    "thesis": "thesis",
    "techreport": "report",
    "report": "report",
    "legislation": "legislation",
    "standard": "standard",
    "software": "software",
    "dataset": "dataset",
    "online": "webpage",
    "misc": "article",
}

_RIS_TYPE_MAP: dict[str, CslType] = {
    "JOUR": "article-journal",
    "EJOUR": "article-journal",
    "CONF": "paper-conference",
    "CPAPER": "paper-conference",
    "BOOK": "book",
    "CHAP": "chapter",
    "THES": "thesis",
    "RPRT": "report",
    "DATA": "dataset",
    "COMP": "software",
    "STAT": "legislation",
    "STAND": "standard",
    "ELEC": "webpage",
    "GEN": "article",
}


def _infer_attestation_reason(
    csl_type: CslType,
    yok_thesis_no: str | None,
    default_reason: AttestationReason,
) -> AttestationReason:
    if yok_thesis_no or csl_type == "thesis":
        return "yok_thesis_awaiting_pdf"
    if csl_type == "book":
        return "printed_book"
    if csl_type in ("legislation", "standard"):
        return "legal_or_technical_standard"
    if csl_type == "report":
        return "institutional_report"
    return default_reason


_BIB_HEADER_RE = re.compile(r"@([A-Za-z]+)\s*([\{\(])\s*([^,\s{}\(\)]*)\s*(,)?")
_BIB_FIELD_KEY_RE = re.compile(r"\s*([A-Za-z0-9_-]+)\s*=\s*")
_BIB_KNOWN_NEXT_FIELD_RE = re.compile(
    r"\s*(?:title|author|year|journal|booktitle|school|publisher|volume|number|"
    r"pages|doi|isbn|url|abstract|month|editor|issn|note|keywords|yok_thesis_no|"
    r"language|series|address|edition|chapter|howpublished|organization|institution)"
    r"\s*=\s*(?:[\{\"\d]|[A-Za-z0-9_-])",
    re.IGNORECASE,
)
_RIS_LINE_RE = re.compile(r"^([A-Z0-9]{2})\s{1,2}-\s?(.*)$")

_LATEX_SYMBOL_ACCENTS: dict[str, str] = {
    "'": "\u0301",
    "`": "\u0300",
    "^": "\u0302",
    '"': "\u0308",
    "~": "\u0303",
    "=": "\u0304",
    ".": "\u0307",
}

_LATEX_LETTER_ACCENTS: dict[str, str] = {
    "c": "\u0327",
    "u": "\u0306",
    "v": "\u030c",
    "H": "\u030b",
    "r": "\u030a",
    "k": "\u0328",
    "d": "\u0323",
    "b": "\u0331",
}

_LATEX_SPECIAL_LETTERS: dict[str, str] = {
    "i": "ı",
    "j": "ȷ",
    "ss": "ß",
    "o": "ø",
    "O": "Ø",
    "ae": "æ",
    "AE": "Æ",
    "oe": "œ",
    "OE": "Œ",
    "aa": "å",
    "AA": "Å",
    "l": "ł",
    "L": "Ł",
}

_LATEX_BRACED_SYM_ACCENT_RE = re.compile(r"\{\\(['`\^\"~=.])\{?(\\i|\\j|[A-Za-z])\}?\}")
_LATEX_SYM_BRACED_ARG_RE = re.compile(r"\\(['`\^\"~=.])\{(\\i|\\j|[A-Za-z])\}")
_LATEX_SYM_BARE_NONQUOTE_RE = re.compile(r"\\(['`\^~=.])([A-Za-z])")
_LATEX_UMLAUT_BARE_RE = re.compile(r'\\"([AEIOUYaeiouy])')
_LATEX_BRACED_LTR_ACCENT_RE = re.compile(r"\{\\([cuvHrkdb])(?:\s+|\{)(\\i|\\j|[A-Za-z])\}?\}")
_LATEX_LTR_ACCENT_RE = re.compile(r"\\([cuvHrkdb])(?:\{(\\i|\\j|[A-Za-z])\}|\s+([A-Za-z]))")
_LATEX_SPECIAL_LTR_RE = re.compile(
    r"\{\\(ss|ae|AE|oe|OE|aa|AA|o|O|l|L|i|j)\}|\\(ss|ae|AE|oe|OE|aa|AA|o|O|l|L|i|j)(?:\{\}|(?![A-Za-z]))"
)
_LATEX_SIMPLE_ESCAPE_RE = re.compile(r"\\([&%#$_])")

_SENTINEL_LBRACE = "\ue001"
_SENTINEL_RBRACE = "\ue002"
_SENTINEL_BSLASH = "\ue003"


def _apply_combining_accent(accent_cmd: str, target: str, table: dict[str, str]) -> str:
    comb = table.get(accent_cmd)
    if not comb:
        return target
    base = target[1:] if target in ("\\i", "\\j") else target
    return unicodedata.normalize("NFC", base + comb)


def _unescape_bibtex_text(
    text: str,
    *,
    quoted_delim: bool = False,
    strip: bool = True,
) -> str:
    """Unescape BibTeX/LaTeX special characters and Turkish/European diacritics in O(N)."""
    if "\\" not in text and "{" not in text and "}" not in text:
        collapsed = re.sub(r"\s+", " ", text)
        return collapsed.strip() if strip else collapsed

    out = text
    # Preserve literal escaped braces/backslashes before stripping BibTeX grouping braces
    out = out.replace(r"{\textbackslash}", _SENTINEL_BSLASH)
    out = out.replace(r"\textbackslash{}", _SENTINEL_BSLASH)
    out = out.replace(r"{\textbraceleft}", _SENTINEL_LBRACE)
    out = out.replace(r"\textbraceleft{}", _SENTINEL_LBRACE)
    out = out.replace(r"{\textbraceright}", _SENTINEL_RBRACE)
    out = out.replace(r"\textbraceright{}", _SENTINEL_RBRACE)
    out = out.replace(r"{\textasciicircum}", "^")
    out = out.replace(r"\textasciicircum{}", "^")
    out = out.replace(r"{\textasciitilde}", "~")
    out = out.replace(r"\textasciitilde{}", "~")

    # LaTeX accents (braced first, then unbraced)
    out = _LATEX_BRACED_SYM_ACCENT_RE.sub(
        lambda m: _apply_combining_accent(m.group(1), m.group(2), _LATEX_SYMBOL_ACCENTS),
        out,
    )
    out = _LATEX_SYM_BRACED_ARG_RE.sub(
        lambda m: _apply_combining_accent(m.group(1), m.group(2), _LATEX_SYMBOL_ACCENTS),
        out,
    )
    out = _LATEX_SYM_BARE_NONQUOTE_RE.sub(
        lambda m: _apply_combining_accent(m.group(1), m.group(2), _LATEX_SYMBOL_ACCENTS),
        out,
    )
    if not quoted_delim:
        out = _LATEX_UMLAUT_BARE_RE.sub(
            lambda m: _apply_combining_accent('"', m.group(1), _LATEX_SYMBOL_ACCENTS),
            out,
        )
    out = _LATEX_BRACED_LTR_ACCENT_RE.sub(
        lambda m: _apply_combining_accent(m.group(1), m.group(2), _LATEX_LETTER_ACCENTS),
        out,
    )
    out = _LATEX_LTR_ACCENT_RE.sub(
        lambda m: _apply_combining_accent(
            m.group(1),
            m.group(2) or m.group(3),
            _LATEX_LETTER_ACCENTS,
        ),
        out,
    )
    out = _LATEX_SPECIAL_LTR_RE.sub(
        lambda m: _LATEX_SPECIAL_LETTERS.get(m.group(1) or m.group(2), m.group(0)),
        out,
    )
    out = _LATEX_SIMPLE_ESCAPE_RE.sub(r"\1", out)
    out = out.replace('\\"', '"')
    out = out.replace("{", "").replace("}", "")
    out = (
        out.replace(_SENTINEL_LBRACE, "{")
        .replace(_SENTINEL_RBRACE, "}")
        .replace(_SENTINEL_BSLASH, "\\")
    )
    out = unicodedata.normalize("NFC", out)
    collapsed = re.sub(r"\s+", " ", out)
    return collapsed.strip() if strip else collapsed


def _unwrap_outer_bibtex_delim(val: str) -> tuple[str, bool]:
    cleaned = val.strip()
    if len(cleaned) >= 2 and cleaned[0] == "{" and cleaned[-1] == "}":
        return cleaned[1:-1], False
    if len(cleaned) >= 2 and cleaned[0] == '"' and cleaned[-1] == '"':
        return cleaned[1:-1], True
    if cleaned.startswith("{") and not cleaned.endswith("}"):
        return cleaned[1:], False
    return cleaned, False


def _strip_bibtex_braces(val: str, *, strip: bool = True) -> str:
    inner, quoted = _unwrap_outer_bibtex_delim(val)
    return _unescape_bibtex_text(inner, quoted_delim=quoted, strip=strip)


def _is_fully_braced_group(text: str) -> bool:
    """Return True if ``text`` is wrapped in a single matching ``{...}`` pair (corporate author)."""
    s = text.strip()
    if len(s) < 2 or s[0] != "{" or s[-1] != "}":
        return False
    depth = 0
    for idx, ch in enumerate(s):
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0 and idx < len(s) - 1:
                return False
    return depth == 0


def _split_bibtex_authors(raw_author_val: str) -> list[CslAuthor]:
    """Split BibTeX author field at brace-depth 0, preserving braced corporate literals."""
    inner, quoted = _unwrap_outer_bibtex_delim(raw_author_val)
    if not inner.strip():
        return []

    parts: list[str] = []
    buf: list[str] = []
    depth = 0
    i = 0
    n = len(inner)
    while i < n:
        ch = inner[i]
        if ch == "{":
            depth += 1
            buf.append(ch)
            i += 1
            continue
        if ch == "}":
            depth = max(0, depth - 1)
            buf.append(ch)
            i += 1
            continue
        if depth == 0 and ch.isspace():
            # Check for whitespace-delimited "and" separator at brace depth 0
            j = i
            while j < n and inner[j].isspace():
                j += 1
            if (
                j + 3 < n
                and inner[j : j + 3].lower() == "and"
                and inner[j + 3].isspace()
            ):
                k = j + 3
                while k < n and inner[k].isspace():
                    k += 1
                chunk = "".join(buf).strip()
                if chunk:
                    parts.append(chunk)
                buf = []
                i = k
                continue
        buf.append(ch)
        i += 1

    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)

    authors: list[CslAuthor] = []
    for part in parts:
        stripped = part.strip()
        if not stripped:
            continue
        if _is_fully_braced_group(stripped):
            lit = _unescape_bibtex_text(stripped[1:-1], quoted_delim=quoted)
            if lit:
                authors.append(CslAuthor(literal=lit))
            continue
        cleaned = _unescape_bibtex_text(stripped, quoted_delim=quoted)
        if cleaned:
            authors.append(split_author_name(cleaned))
    return authors


def _parse_bibtex(text: str) -> list[dict[str, Any]]:
    """Parse BibTeX entries in linear time O(N) with brace/quote recovery and LaTeX fidelity."""
    entries: list[dict[str, Any]] = []
    string_macros: dict[str, str] = {}
    pos = 0
    length = len(text)

    while pos < length:
        at = text.find("@", pos)
        if at == -1:
            break
        header_match = _BIB_HEADER_RE.match(text, at)
        if not header_match:
            pos = at + 1
            continue
        entry_type = header_match.group(1).lower()
        open_delim = header_match.group(2)
        close_delim = "}" if open_delim == "{" else ")"
        citekey = header_match.group(3).strip()
        has_comma = bool(header_match.group(4))
        if entry_type not in ("comment", "preamble", "string") and (not citekey or not has_comma):
            pos = at + 1
            continue
        cursor = header_match.end() if has_comma else (header_match.start(3))
        depth = 1
        in_quote = False
        start_body = cursor
        malformed_braces = False

        while cursor < length and depth > 0:
            ch = text[cursor]
            if in_quote:
                if ch == "\\" and cursor + 1 < length:
                    cursor += 2
                    continue
                if ch == '"':
                    in_quote = False
                    cursor += 1
                    continue
                if (
                    ch == "@"
                    and cursor > start_body
                    and text[cursor - 1] in "\r\n"
                    and _BIB_HEADER_RE.match(text, cursor)
                ):
                    # Unmatched quote recovery: never swallow the next BibTeX entry
                    malformed_braces = True
                    in_quote = False
                    break
                cursor += 1
                continue
            # Only treat '"' as a string delimiter at entry field level (depth == 1),
            # never inside braced values like title={12" Wafer Fabrication}!
            if ch == '"' and depth == 1:
                in_quote = True
                cursor += 1
                continue
            if (
                ch == "@"
                and cursor > start_body
                and text[cursor - 1] in "\r\n"
                and _BIB_HEADER_RE.match(text, cursor)
            ):
                # Recover cleanly so an unbalanced brace cannot swallow the next entry.
                malformed_braces = True
                break
            if ch == open_delim:
                depth += 1
            elif ch == close_delim:
                depth -= 1
            elif open_delim == "(" and ch == "{":
                depth += 1
            elif open_delim == "(" and ch == "}":
                depth = max(1, depth - 1)
            cursor += 1

        if depth == 0:
            body = text[start_body : cursor - 1]
        else:
            malformed_braces = True
            body = text[start_body:cursor]
        pos = cursor
        if entry_type in ("comment", "preamble"):
            continue
        if entry_type == "string":
            km = _BIB_FIELD_KEY_RE.match(body, 0)
            if km:
                mkey = km.group(1).lower()
                mval = _strip_bibtex_braces(body[km.end() :].strip().rstrip(","))
                if mkey and mval:
                    string_macros[mkey] = mval
            continue

        fields: dict[str, str] = {}
        raw_fields: dict[str, str] = {}
        idx = 0
        body_len = len(body)
        while idx < body_len:
            while idx < body_len and body[idx] in " ,\t\r\n})":
                idx += 1
            if idx >= body_len:
                break
            key_match = _BIB_FIELD_KEY_RE.match(body, idx)
            if not key_match:
                next_comma = body.find(",", idx)
                next_nl = body.find("\n", idx)
                if next_comma == -1 and next_nl == -1:
                    break
                if next_comma == -1:
                    idx = next_nl + 1
                elif next_nl == -1:
                    idx = next_comma + 1
                else:
                    idx = min(next_comma, next_nl) + 1
                continue
            field_name = key_match.group(1).lower()
            idx = key_match.end()
            if idx >= body_len:
                break

            raw_parts: list[str] = []
            cleaned_parts: list[str] = []
            while idx < body_len:
                while idx < body_len and body[idx] in " \t\r\n":
                    idx += 1
                if idx >= body_len:
                    break
                if body[idx] == "{":
                    b_depth = 1
                    val_start = idx
                    idx += 1
                    while idx < body_len and b_depth > 0:
                        ch = body[idx]
                        if ch == "{":
                            b_depth += 1
                        elif ch == "}":
                            b_depth -= 1
                        elif ch == "," and _BIB_KNOWN_NEXT_FIELD_RE.match(body, idx + 1):
                            # BUG-15 recovery: unbalanced brace must not swallow next field
                            malformed_braces = True
                            break
                        idx += 1
                    if b_depth != 0:
                        malformed_braces = True
                    part_raw = body[val_start:idx]
                    raw_parts.append(part_raw)
                    cleaned_parts.append(_strip_bibtex_braces(part_raw, strip=False))
                elif body[idx] == '"':
                    val_start = idx
                    idx += 1
                    while idx < body_len:
                        if body[idx] == "\\" and idx + 1 < body_len:
                            idx += 2
                            continue
                        if body[idx] == '"':
                            idx += 1
                            break
                        idx += 1
                    part_raw = body[val_start:idx]
                    raw_parts.append(part_raw)
                    cleaned_parts.append(_strip_bibtex_braces(part_raw, strip=False))
                else:
                    val_start = idx
                    while idx < body_len and body[idx] not in ",#\r\n})":
                        idx += 1
                    token = body[val_start:idx].strip()
                    resolved = string_macros.get(token.lower(), token)
                    raw_parts.append(token)
                    cleaned_parts.append(_unescape_bibtex_text(resolved, strip=False))

                while idx < body_len and body[idx] in " \t\r\n":
                    idx += 1
                if idx < body_len and body[idx] == "#":
                    idx += 1
                    continue
                break

            raw_fields[field_name] = "".join(raw_parts)
            fields[field_name] = re.sub(r"\s+", " ", "".join(cleaned_parts)).strip()
            while idx < body_len and body[idx] in " ,\t\r\n":
                idx += 1

        authors = _split_bibtex_authors(raw_fields.get("author", ""))
        year_str = fields.get("year", "")
        year = int(year_str[:4]) if len(year_str) >= 4 and year_str[:4].isdigit() else None
        yok_match = re.search(r"\b([0-9]{4,10})\b", fields.get("yok_thesis_no", ""))
        entry_dict: dict[str, Any] = {
            "citekey": citekey,
            "type": _BIBTEX_TYPE_MAP.get(entry_type, "article"),
            "title": fields.get("title", ""),
            "authors": authors,
            "year": year,
            "venue": (
                fields.get("journal")
                or fields.get("booktitle")
                or fields.get("school")
                or fields.get("institution")
                or fields.get("howpublished")
                or fields.get("publisher")
            ),
            "volume": fields.get("volume"),
            "issue": fields.get("number"),
            "page": fields.get("pages"),
            "doi": fields.get("doi"),
            "isbn": fields.get("isbn"),
            "issn": fields.get("issn"),
            "url": fields.get("url"),
            "language": fields.get("language"),
            "abstract": fields.get("abstract"),
            "yok_thesis_no": yok_match.group(1) if yok_match else None,
        }
        if malformed_braces:
            entry_dict["parse_warning"] = "Unbalanced BibTeX braces recovered."
        entries.append(entry_dict)
    return entries


_RIS_VENUE_PRECEDENCE: tuple[str, ...] = ("JF", "JO", "T2", "PB")


def _parse_ris(text: str) -> list[dict[str, Any]]:
    """Parse RIS entries with multiline continuation support and JF > JO > T2 > PB precedence."""
    entries: list[dict[str, Any]] = []
    current: dict[str, Any] = {}
    authors: list[CslAuthor] = []
    secondary_authors: list[CslAuthor] = []
    venue_by_tag: dict[str, str] = {}
    start_page: str | None = None
    end_page: str | None = None
    last_tag: str | None = None

    def flush() -> None:
        nonlocal current, authors, secondary_authors, venue_by_tag, start_page, end_page, last_tag
        if current.get("title"):
            page = (
                f"{start_page}-{end_page}"
                if start_page and end_page and start_page != end_page
                else start_page
            )
            current["authors"] = list(authors or secondary_authors)
            for vtag in _RIS_VENUE_PRECEDENCE:
                if venue_by_tag.get(vtag):
                    current["venue"] = venue_by_tag[vtag]
                    break
            if page:
                current["page"] = page
            entries.append(current)
        current = {}
        authors = []
        secondary_authors = []
        venue_by_tag = {}
        start_page = None
        end_page = None
        last_tag = None

    for line in text.splitlines():
        m = _RIS_LINE_RE.match(line)
        if not m:
            cont = line.strip()
            if not cont or last_tag is None:
                continue
            if last_tag in ("TI", "T1"):
                prev = current.get("title", "")
                current["title"] = f"{prev} {cont}".strip()
            elif last_tag in ("AB", "N2"):
                prev = current.get("abstract", "")
                current["abstract"] = f"{prev} {cont}".strip()
            elif last_tag in ("JO", "JF", "T2", "PB"):
                prev = venue_by_tag.get(last_tag, "")
                venue_by_tag[last_tag] = f"{prev} {cont}".strip()
            elif last_tag == "N1":
                yok = re.search(
                    r"yok[_ -]?thesis[_ -]?no\s*[:=]\s*([0-9]{4,10})", cont, re.IGNORECASE
                )
                if yok:
                    current["yok_thesis_no"] = yok.group(1)
            continue
        tag, value = m.group(1), m.group(2).strip()
        last_tag = tag
        if tag == "TY":
            flush()
            current["type"] = _RIS_TYPE_MAP.get(value.upper(), "article")
            last_tag = "TY"
        elif tag == "ER":
            flush()
        elif tag in ("TI", "T1"):
            current["title"] = value
        elif tag in ("AU", "A1"):
            if value:
                authors.append(split_author_name(value))
        elif tag == "A2":
            if value:
                secondary_authors.append(split_author_name(value))
        elif tag in ("PY", "Y1"):
            ym = re.search(r"\b(1[89][0-9]{2}|20[0-9]{2})\b", value)
            if ym:
                current["year"] = int(ym.group(1))
        elif tag == "DA" and "year" not in current:
            ym = re.search(r"\b(1[89][0-9]{2}|20[0-9]{2})\b", value)
            if ym:
                current["year"] = int(ym.group(1))
        elif tag in ("JF", "JO", "T2", "PB"):
            if value and tag not in venue_by_tag:
                venue_by_tag[tag] = value
        elif tag == "VL":
            current["volume"] = value
        elif tag == "IS":
            current["issue"] = value
        elif tag == "SP":
            start_page = value
        elif tag == "EP":
            end_page = value
        elif tag == "DO":
            current["doi"] = value
        elif tag == "SN":
            if len(re.sub(r"[^0-9Xx]", "", value)) in (10, 13):
                current["isbn"] = value
        elif tag == "UR":
            current["url"] = value
        elif tag == "LA":
            if value:
                current["language"] = value
        elif tag == "ID":
            if value:
                current["citekey"] = value
        elif tag in ("AB", "N2"):
            if value and ("abstract" not in current or tag == "AB"):
                current["abstract"] = value
        elif tag == "N1":
            yok = re.search(r"yok[_ -]?thesis[_ -]?no\s*[:=]\s*([0-9]{4,10})", value, re.IGNORECASE)
            if yok:
                current["yok_thesis_no"] = yok.group(1)
    flush()
    return entries


def _parse_json_items(text: str) -> list[dict[str, Any]]:
    try:
        loaded = json.loads(text)
    except json.JSONDecodeError:
        loaded = safe_load_yaml(text)
    if isinstance(loaded, dict):
        if isinstance(loaded.get("sources"), list):
            raw_list = loaded["sources"]
        elif isinstance(loaded.get("items"), list):
            raw_list = loaded["items"]
        else:
            raw_list = [loaded]
    elif isinstance(loaded, list):
        raw_list = loaded
    else:
        raise ValueError("JSON/YAML metadata import must be an object or array of objects.")

    parsed: list[dict[str, Any]] = []
    for item in raw_list:
        if not isinstance(item, dict):
            continue
        raw_csl = item.get("csl")
        csl_part: dict[str, Any] = raw_csl if isinstance(raw_csl, dict) else item
        raw_ids = item.get("identifiers")
        ids_part: dict[str, Any] = raw_ids if isinstance(raw_ids, dict) else {}

        raw_authors = csl_part.get("author") or csl_part.get("authors") or []
        authors: list[CslAuthor] = []
        if isinstance(raw_authors, list):
            for a in raw_authors:
                if isinstance(a, CslAuthor):
                    authors.append(a)
                elif isinstance(a, dict):
                    authors.append(
                        CslAuthor(
                            family=a.get("family"),
                            given=a.get("given"),
                            literal=a.get("literal") or a.get("name"),
                        )
                    )
                elif isinstance(a, str) and a.strip():
                    authors.append(split_author_name(a))

        year = item.get("year")
        raw_issued = csl_part.get("issued")
        if year is None and isinstance(raw_issued, dict):
            dp = raw_issued.get("date-parts") or raw_issued.get("date_parts")
            if isinstance(dp, list) and dp and isinstance(dp[0], list) and dp[0]:
                year = dp[0][0]
        if isinstance(year, str) and year.isdigit():
            year = int(year)

        raw_type = str(csl_part.get("type") or item.get("type") or "article").strip()
        valid_csl_types = set(_BIBTEX_TYPE_MAP.values())
        csl_type: CslType = raw_type if raw_type in valid_csl_types else "article"  # type: ignore[assignment]

        parsed.append(
            {
                "source_id": item.get("source_id"),
                "citekey": item.get("citekey") or csl_part.get("id"),
                "type": csl_type,
                "title": str(csl_part.get("title") or "").strip(),
                "authors": authors,
                "year": year if isinstance(year, int) else None,
                "venue": (
                    csl_part.get("container-title")
                    or csl_part.get("container_title")
                    or item.get("venue")
                ),
                "volume": csl_part.get("volume"),
                "issue": csl_part.get("issue"),
                "page": csl_part.get("page"),
                "doi": ids_part.get("doi") or csl_part.get("DOI") or item.get("doi"),
                "isbn": ids_part.get("isbn") or csl_part.get("ISBN") or item.get("isbn"),
                "url": csl_part.get("URL") or item.get("url"),
                "language": csl_part.get("language") or item.get("language"),
                "abstract": csl_part.get("abstract") or item.get("abstract"),
                "yok_thesis_no": ids_part.get("yok_thesis_no") or item.get("yok_thesis_no"),
                "openalex_id": ids_part.get("openalex_id") or item.get("openalex_id"),
                "pmid": ids_part.get("pmid") or item.get("pmid"),
                "pmcid": ids_part.get("pmcid") or item.get("pmcid"),
                "arxiv_id": ids_part.get("arxiv_id") or item.get("arxiv_id"),
                "reason": item.get("reason"),
                "attested_by": item.get("attested_by"),
                "notes": item.get("notes"),
            }
        )
    return parsed


def _detect_format(path: Path | None, raw_text: str, explicit_fmt: str) -> str:
    if explicit_fmt != "auto":
        return explicit_fmt
    if path is not None:
        ext = path.suffix.lower()
        if ext == ".bib":
            return "bibtex"
        if ext == ".ris":
            return "ris"
        if ext in (".json", ".yml", ".yaml"):
            return "json"
    stripped = raw_text.lstrip()
    if stripped.startswith("{") or stripped.startswith("["):
        return "json"
    if re.search(r"^TY\s{1,2}-", stripped, re.MULTILINE):
        return "ris"
    if "@" in stripped and ("{" in stripped or "(" in stripped):
        return "bibtex"
    return "json"


def import_metadata(
    ws: Workspace,
    *,
    input_path: Path | str | None = None,
    raw_text: str | None = None,
    fmt: str = "auto",
    attested_by: str = "researcher",
    attestation_reason: AttestationReason = "paywalled_paper",
    notes: str | None = None,
    save: bool = True,
) -> ImportResult:
    """Import local BibTeX/RIS/JSON metadata with ASySD dedup and monotonic survivorship.

    Guarantees (R23-021, R23-061):
    - Deduplicates within the imported batch and against existing ``sources/catalog.json``
      using O(N log N) ASySD 6-key blocking and hard vetoes.
    - NEVER overwrites ``RETRACTED_BLOCKED`` or ``L1_FULLTEXT_SPAN`` catalog records with
      ``L3_METADATA_CITED`` / ``verified`` metadata.
    - Persists audited merge/gray-zone decisions to ``sources/dedup_log.jsonl`` under lock.
    """
    path_obj: Path | None = None
    if raw_text is None:
        if input_path is None:
            raise ValueError("Provide either input_path or raw_text for metadata import.")
        path_obj = Path(input_path)
        if not path_obj.is_file():
            raise FileNotFoundError(f"Import file not found: {path_obj}")
        raw_text = read_text_utf8(path_obj)

    detected = _detect_format(path_obj, raw_text, fmt)
    if detected == "bibtex":
        items = _parse_bibtex(raw_text)
    elif detected == "ris":
        items = _parse_ris(raw_text)
    elif detected == "json":
        items = _parse_json_items(raw_text)
    else:
        raise ValueError(f"Unsupported import format: {detected!r}")

    warnings: list[CliMessage] = []
    dedup_log_entries: list[dict[str, Any]] = []
    all_gray_zone: list[GrayZonePair] = []
    batch_citekeys: set[str] = set()
    raw_candidates: list[SourceRecord] = []

    for item in items:
        if item.get("parse_warning"):
            warnings.append(
                CliMessage(
                    code="BIBTEX_UNBALANCED_BRACES",
                    message=f"{item['parse_warning']} (citekey={item.get('citekey')!r})",
                )
            )
        title = str(item.get("title") or "").strip()
        if not title:
            warnings.append(
                CliMessage(
                    code="SKIPPED_UNTITLED_ENTRY",
                    message="Skipped imported metadata entry with empty title.",
                )
            )
            continue

        authors: list[CslAuthor] = item.get("authors") or []
        year = item.get("year")
        doi = clean_doi_for_schema(item.get("doi"))
        yok_no = str(item["yok_thesis_no"]).strip() if item.get("yok_thesis_no") else None
        if yok_no and not re.match(r"^[0-9]{4,10}$", yok_no):
            yok_no = None

        csl_type: CslType = item.get("type") or ("thesis" if yok_no else "article")
        first_author = (
            (authors[0].family or authors[0].literal or authors[0].given) if authors else None
        )
        source_id = make_source_id(
            doi=doi,
            arxiv_id=item.get("arxiv_id"),
            openalex_id=clean_openalex_id(item.get("openalex_id")),
            title=title,
            year=year,
            first_author=first_author,
            explicit_id=item.get("source_id"),
        )
        raw_citekey = item.get("citekey")
        if (
            isinstance(raw_citekey, str)
            and re.match(r"^[A-Za-z][A-Za-z0-9_:-]{2,64}$", raw_citekey)
            and raw_citekey not in batch_citekeys
        ):
            citekey = raw_citekey
            batch_citekeys.add(citekey)
        else:
            citekey = make_citekey(authors, year, title, existing=batch_citekeys)

        reason: AttestationReason = item.get("reason") or _infer_attestation_reason(
            csl_type, yok_no, attestation_reason
        )
        note_val = item.get("notes") or notes or f"Imported from local {detected.upper()} metadata"
        attest = UserAttestation(
            attested_by=str(item.get("attested_by") or attested_by),
            reason=reason,
            notes=str(note_val)[:500],
        )

        record = SourceRecord(
            source_id=source_id,
            citekey=citekey,
            csl=CslItem(
                id=citekey,
                type=csl_type,
                title=title,
                author=authors or None,
                issued=CslIssued(date_parts=[[year]]) if year else None,
                container_title=item.get("venue"),
                volume=item.get("volume"),
                issue=item.get("issue"),
                page=item.get("page"),
                DOI=doi,
                ISBN=item.get("isbn"),
                URL=item.get("url"),
                language=item.get("language"),
                abstract=item.get("abstract"),
            ),
            identifiers=SourceIdentifiers(
                doi=doi,
                openalex_id=clean_openalex_id(item.get("openalex_id")),
                pmid=clean_pmid(item.get("pmid")),
                pmcid=clean_pmcid(item.get("pmcid")),
                arxiv_id=item.get("arxiv_id"),
                isbn=item.get("isbn"),
                yok_thesis_no=yok_no,
            ),
            evidence_tier=EvidenceTier.L3_METADATA_CITED,
            user_attestation=attest,
            lifecycle_status="verified",
            verification=SourceVerification(
                status=VerificationStatus.MANUAL_HITL_VERIFIED,
                retraction_status="unchecked",
                vor_status="not_applicable"
                if csl_type in ("book", "thesis", "legislation", "standard", "report")
                else "unknown",
                sources_consulted=["manual_hitl"],
            ),
            files=SourceFiles(ingest_method="metadata_only"),
            tags=["local_import", f"import_{detected}"],
        )
        raw_candidates.append(record)

    # Step 1: Within-batch ASySD deduplication
    batch_unique: list[SourceRecord] = []
    merged_count = 0
    if raw_candidates:
        batch_run = deduplicate_records(raw_candidates)
        all_gray_zone.extend(batch_run.gray_zone_pairs)
        seen_batch_ids: set[str] = set()
        for cluster in batch_run.clusters:
            members = [raw_candidates[idx] for idx in cluster.member_indices]
            canonical = members[0]
            for extra in members[1:]:
                canonical = merge_source_records_monotonic(
                    canonical,
                    extra,
                    preserve_existing_identity=True,
                )
            if canonical.source_id in seen_batch_ids:
                canonical.source_id = make_source_id(
                    explicit_id=f"{canonical.source_id}-{len(seen_batch_ids) + 1}",
                )
            seen_batch_ids.add(canonical.source_id)
            batch_unique.append(canonical)
            if len(members) > 1:
                merged_count += len(members) - 1
                dedup_log_entries.append(
                    make_dedup_log_entry(
                        operation="import",
                        cluster_id=cluster.cluster_id,
                        decision="auto_merge",
                        canonical_source_id=canonical.source_id,
                        duplicate_source_ids=[m.source_id for m in members[1:]],
                        match_rule=cluster.match_rule,
                        score=cluster.min_score,
                        providers=[f"import_{detected}"],
                    )
                )

    # Step 2: Catalog-level ASySD dedup + monotonic survivorship under lock
    imported: list[SourceRecord] = []
    saved_new_or_merged = 0

    def _reconcile_against_catalog(catalog: Any) -> None:
        nonlocal merged_count, saved_new_or_merged
        existing_citekeys = {s.citekey for s in catalog.sources}
        cat_matches, cat_gray = match_records_against_catalog(catalog.sources, batch_unique)
        all_gray_zone.extend(cat_gray)

        for idx, cand in enumerate(batch_unique):
            matched_existing: SourceRecord | None = None
            match_rule = "exact_source_id"
            match_score = 1.0

            if idx in cat_matches:
                ex_idx, ev = cat_matches[idx]
                matched_existing = catalog.sources[ex_idx]
                match_rule = ev.match_rule
                match_score = ev.score
            else:
                by_id = catalog.get_by_id(cand.source_id)
                if by_id is not None:
                    id_ev = evaluate_pair(by_id, cand)
                    if id_ev.veto_reason is None:
                        matched_existing = by_id
                        match_rule = id_ev.match_rule or "exact_source_id"
                        match_score = max(id_ev.score, 0.95)
                    else:
                        # Hard veto (e.g., distinct valid DOIs): never collide on source_id
                        cand.source_id = make_source_id(
                            explicit_id=f"{cand.source_id}-{len(catalog.sources) + idx + 1}"
                        )

            if matched_existing is not None:
                merged = merge_source_records_monotonic(
                    matched_existing,
                    cand,
                    preserve_existing_identity=True,
                )
                merged_count += 1
                if (
                    matched_existing.evidence_tier == EvidenceTier.RETRACTED_BLOCKED
                    or matched_existing.verification.retraction_status == "retracted"
                ):
                    warnings.append(
                        CliMessage(
                            code="IMPORT_PRESERVED_RETRACTED",
                            message=(
                                f"Imported entry matched retracted source "
                                f"{matched_existing.source_id}; preserved RETRACTED_BLOCKED "
                                "status fail-closed (R23-021)."
                            ),
                        )
                    )
                elif matched_existing.evidence_tier == EvidenceTier.L1_FULLTEXT_SPAN:
                    warnings.append(
                        CliMessage(
                            code="IMPORT_PRESERVED_L1_FULLTEXT",
                            message=(
                                f"Imported entry matched L1 full-text source "
                                f"{matched_existing.source_id}; preserved L1_FULLTEXT_SPAN "
                                "and local files monotonically."
                            ),
                        )
                    )
                else:
                    warnings.append(
                        CliMessage(
                            code="IMPORT_MERGED_EXISTING",
                            message=(
                                f"Imported entry deduplicated into existing catalog source "
                                f"{matched_existing.source_id} ({match_rule}, score={match_score})."
                            ),
                        )
                    )
                dedup_log_entries.append(
                    make_dedup_log_entry(
                        operation="import",
                        cluster_id=f"imp-{matched_existing.source_id}",
                        decision="auto_merge",
                        canonical_source_id=matched_existing.source_id,
                        duplicate_source_ids=[cand.source_id],
                        match_rule=match_rule,
                        score=match_score,
                        providers=[f"import_{detected}"],
                    )
                )
                if save:
                    catalog.upsert(merged)
                    saved_new_or_merged += 1
                imported.append(merged)
                continue

            # Brand-new catalog source: ensure unique citekey against locked catalog
            if cand.citekey in existing_citekeys:
                new_ck = make_citekey(
                    cand.csl.author or [],
                    (
                        cand.csl.issued.date_parts[0][0]
                        if cand.csl.issued and cand.csl.issued.date_parts
                        else None
                    ),
                    cand.csl.title,
                    existing=existing_citekeys,
                )
                cand.citekey = new_ck
                cand.csl.id = new_ck
            else:
                existing_citekeys.add(cand.citekey)
            if save:
                catalog.upsert(cand)
                saved_new_or_merged += 1
            imported.append(cand)

    if save:
        with ws.update_catalog() as catalog:
            _reconcile_against_catalog(catalog)
    else:
        _reconcile_against_catalog(ws.load_catalog())

    for gz in all_gray_zone:
        dedup_log_entries.append(
            make_dedup_log_entry(
                operation="import",
                cluster_id=f"gz-{gz.left_index}-{gz.right_index}",
                decision="gray_zone",
                canonical_source_id=gz.left_label,
                duplicate_source_ids=[gz.right_label],
                match_rule=gz.match_rule,
                score=gz.score,
                adjudicated_by="pending_human_review",
            )
        )

    if dedup_log_entries:
        append_dedup_log(ws, dedup_log_entries)
    if all_gray_zone:
        write_gray_zone_packet(ws, all_gray_zone, operation="import")
        warnings.append(
            CliMessage(
                code="DEDUP_GRAY_ZONE_DETECTED",
                message=(
                    f"Detected {len(all_gray_zone)} uncertain gray-zone duplicate pair(s) during "
                    "import; preserved both records and wrote review packet under .research/dedup/."
                ),
            )
        )

    ev = record_event(
        ws,
        activity_type="api_discovery",
        tool_name="ri discover import",
        generated_entity_ids=[r.source_id for r in imported],
        input_sha256=sha256_bytes(raw_text.encode("utf-8")),
        llm_involved=False,
        disclosure_category="none",
        human_verified=True,
        summary_note=(
            f"Imported {len(imported)} local {detected.upper()} source(s) "
            f"(merged={merged_count}, gray_zone={len(all_gray_zone)})."
        ),
    )
    _append_search_log_entry(
        ws,
        tool_name="ri discover import",
        branch="database_register" if detected in ("bibtex", "ris") else "other_methods",
        source_kind="local_import",
        query=path_obj.name if path_obj is not None else f"inline:{detected}",
        providers=[f"import_{detected}"],
        raw_count=len(items),
        dedup_count=len(imported),
        saved_count=saved_new_or_merged if save else 0,
        saved=save,
        per_provider_counts={f"import_{detected}": len(items)},
        source_ids=[r.source_id for r in imported] if save else [],
        provenance_event_id=ev.prov_id,
    )
    return ImportResult(
        detected_format=detected,
        imported=imported,
        warnings=warnings,
        provenance_event_id=ev.prov_id,
        merged_count=merged_count,
        gray_zone_count=len(all_gray_zone),
    )
