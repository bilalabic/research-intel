"""Discovery orchestrator: multi-provider search, deduplication, snowballing, and local import.

Implements ADR-010 (Zero-Key Day-1 discovery + graceful OpenAlex degradation) and ADR-009
(L3_METADATA_CITED local BibTeX/RIS/JSON metadata import for YÖK theses, books, paywalls).
"""

from __future__ import annotations

import json
import secrets
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from research_intel.core.io_utils import (
    append_jsonl_locked,
    sha256_bytes,
)
from research_intel.core.provenance import record_event
from research_intel.core.security import redact_secrets
from research_intel.core.text import normalize_doi
from research_intel.core.workspace import Workspace
from research_intel.discovery import arxiv, crossref, europe_pmc, openalex, opencitations
from research_intel.discovery.dedup import (
    GrayZonePair,
    append_dedup_log,
    deduplicate_records,
    make_dedup_log_entry,
    match_records_against_catalog,
    merge_provider_records_monotonic,
    write_gray_zone_packet,
)
from research_intel.discovery.http_client import (
    AcademicHttpClient,
    ProviderRecord,
    get_openalex_api_key,
    make_source_id,
    provider_record_to_source_record,
)
from research_intel.discovery.importers import (
    _BIBTEX_TYPE_MAP as _BIBTEX_TYPE_MAP,
)
from research_intel.discovery.importers import (
    _RIS_TYPE_MAP as _RIS_TYPE_MAP,
)
from research_intel.discovery.importers import (
    ImportResult as ImportResult,
)
from research_intel.discovery.importers import (
    _detect_format as _detect_format,
)
from research_intel.discovery.importers import (
    _infer_attestation_reason as _infer_attestation_reason,
)
from research_intel.discovery.importers import (
    _is_fully_braced_group as _is_fully_braced_group,
)
from research_intel.discovery.importers import (
    _parse_bibtex as _parse_bibtex,
)
from research_intel.discovery.importers import (
    _parse_json_items as _parse_json_items,
)
from research_intel.discovery.importers import (
    _parse_ris as _parse_ris,
)
from research_intel.discovery.importers import (
    _split_bibtex_authors as _split_bibtex_authors,
)
from research_intel.discovery.importers import (
    _strip_bibtex_braces as _strip_bibtex_braces,
)
from research_intel.discovery.importers import (
    _unescape_bibtex_text as _unescape_bibtex_text,
)
from research_intel.discovery.importers import (
    _unwrap_outer_bibtex_delim as _unwrap_outer_bibtex_delim,
)
from research_intel.discovery.importers import (
    import_metadata as import_metadata,
)
from research_intel.discovery.importers import (
    parse_bibtex as parse_bibtex,
)
from research_intel.discovery.importers import (
    parse_json_items as parse_json_items,
)
from research_intel.discovery.importers import (
    parse_ris as parse_ris,
)
from research_intel.schemas.catalog import (
    AuthoritySource,
    SourceRecord,
)
from research_intel.schemas.common import CliMessage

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
        "has_grobid_xml",
        "grobid_xml_url",
        "landing_page_url",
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
    use_opencitations_fallback: bool = True,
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
    oc_cited_by_count = 0
    oc_references_count = 0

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

        def _fetch_cited_by() -> tuple[list[ProviderRecord], list[CliMessage], int]:
            out_recs: list[ProviderRecord] = []
            out_warns: list[CliMessage] = []
            oc_count = 0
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

            if not out_recs and seed_doi and use_opencitations_fallback:
                oc_recs, oc_res = opencitations.get_citations(client, seed_doi, limit=limit)
                if oc_res.ok and oc_recs:
                    out_recs.extend(oc_recs)
                    oc_count = len(oc_recs)
                    out_warns.append(
                        CliMessage(
                            code="OPENCITATIONS_FALLBACK_USED",
                            message=(
                                "OpenCitations Index v2 (CC0) fallback recovered "
                                f"{oc_count} forward citation(s) for {seed_doi}."
                            ),
                        )
                    )
                elif not oc_res.ok and not oc_res.not_found:
                    out_warns.append(
                        CliMessage(
                            code="OPENCITATIONS_CITED_BY_FAILED",
                            message=redact_secrets(
                                f"OpenCitations cited_by fallback failed for {seed_doi}: "
                                f"{oc_res.error_message}"
                            ),
                        )
                    )

            if not oa_id and not out_recs:
                out_warns.append(
                    CliMessage(
                        code="NO_OPENALEX_ID",
                        message=(
                            f"Cannot fetch forward citations (cited_by) for {seed.source_id} "
                            "without an OpenAlex ID or resolvable DOI."
                        ),
                    )
                )
            return out_recs, out_warns, oc_count

        def _fetch_references() -> tuple[list[ProviderRecord], list[CliMessage], int]:
            out_recs: list[ProviderRecord] = []
            out_warns: list[CliMessage] = []
            oc_count = 0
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
            if not out_recs and seed_doi and use_opencitations_fallback:
                oc_refs, oc_res = opencitations.get_references(client, seed_doi, limit=limit)
                if oc_res.ok and oc_refs:
                    out_recs.extend(oc_refs)
                    oc_count = len(oc_refs)
                    out_warns.append(
                        CliMessage(
                            code="OPENCITATIONS_FALLBACK_USED",
                            message=(
                                "OpenCitations Index v2 (CC0) fallback recovered "
                                f"{oc_count} backward reference(s) for {seed_doi}."
                            ),
                        )
                    )
                elif not oc_res.ok and not oc_res.not_found:
                    out_warns.append(
                        CliMessage(
                            code="OPENCITATIONS_REFERENCES_FAILED",
                            message=redact_secrets(
                                f"OpenCitations references fallback failed for {seed_doi}: "
                                f"{oc_res.error_message}"
                            ),
                        )
                    )
            return out_recs, out_warns, oc_count

        if direction == "both" and effective_workers > 1:
            with ThreadPoolExecutor(max_workers=min(effective_workers, 2)) as pool:
                fut_cb = pool.submit(_fetch_cited_by)
                fut_ref = pool.submit(_fetch_references)
                cb_recs, cb_warns, oc_cited_by_count = fut_cb.result()
                ref_recs, ref_warns, oc_references_count = fut_ref.result()
            cited_by_records.extend(cb_recs)
            warnings.extend(cb_warns)
            reference_records.extend(ref_recs)
            warnings.extend(ref_warns)
        else:
            if direction in ("both", "cited_by"):
                cb_recs, cb_warns, oc_cited_by_count = _fetch_cited_by()
                cited_by_records.extend(cb_recs)
                warnings.extend(cb_warns)
            if direction in ("both", "references"):
                ref_recs, ref_warns, oc_references_count = _fetch_references()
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

        oc_used = (oc_cited_by_count + oc_references_count) > 0
        snowball_providers = ["openalex", "crossref"] + (["opencitations"] if oc_used else [])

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
            providers=snowball_providers,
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
                "opencitations_fallback_used": oc_used,
                "opencitations_cited_by_count": oc_cited_by_count,
                "opencitations_references_count": oc_references_count,
            },
            provenance_event_id=ev.prov_id,
        )
    finally:
        if own_http:
            client.close()


__all__ = [
    "SUPPORTED_PROVIDERS",
    "ZERO_KEY_PROVIDERS",
    "DiscoverySearchResult",
    "ImportResult",
    "SnowballDirection",
    "SnowballResult",
    "_BIBTEX_TYPE_MAP",
    "_RIS_TYPE_MAP",
    "_append_search_log_entry",
    "_detect_format",
    "_infer_attestation_reason",
    "_is_fully_braced_group",
    "_parse_bibtex",
    "_parse_json_items",
    "_parse_ris",
    "_split_bibtex_authors",
    "_strip_bibtex_braces",
    "_unescape_bibtex_text",
    "_unwrap_outer_bibtex_delim",
    "deduplicate_provider_records",
    "import_metadata",
    "parse_bibtex",
    "parse_json_items",
    "parse_ris",
    "search_literature",
    "snowball",
]
