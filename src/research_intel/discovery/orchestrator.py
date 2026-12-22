"""Discovery orchestrator: multi-provider search, deduplication, snowballing, and local import.

Implements ADR-010 (Zero-Key Day-1 discovery + graceful OpenAlex degradation) and ADR-009
(L3_METADATA_CITED local BibTeX/RIS/JSON metadata import for YÖK theses, books, paywalls).
"""

from __future__ import annotations

import json
import re
import secrets
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import yaml

from research_intel.core.io_utils import append_jsonl, read_text_utf8, sha256_bytes
from research_intel.core.provenance import record_event
from research_intel.core.security import redact_secrets
from research_intel.core.text import normalize_doi, text_similarity
from research_intel.core.workspace import Workspace
from research_intel.discovery import arxiv, crossref, europe_pmc, openalex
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
    append_jsonl(ws.sources_dir / "search_log.jsonl", entry)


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
    """Merge complementary metadata from a duplicate candidate into ``primary``."""
    if not primary.doi and secondary.doi:
        primary.doi = secondary.doi
    if not primary.openalex_id and secondary.openalex_id:
        primary.openalex_id = secondary.openalex_id
    if not primary.pmid and secondary.pmid:
        primary.pmid = secondary.pmid
    if not primary.pmcid and secondary.pmcid:
        primary.pmcid = secondary.pmcid
    if not primary.arxiv_id and secondary.arxiv_id:
        primary.arxiv_id = secondary.arxiv_id
    if not primary.isbn and secondary.isbn:
        primary.isbn = secondary.isbn
    if not primary.year and secondary.year:
        primary.year = secondary.year
    if not primary.authors and secondary.authors:
        primary.authors = list(secondary.authors)
    if not primary.venue and secondary.venue:
        primary.venue = secondary.venue
    if (not primary.abstract or len(secondary.abstract or "") > len(primary.abstract)) and (
        secondary.abstract
    ):
        primary.abstract = secondary.abstract
    if not primary.oa_pdf_url and secondary.oa_pdf_url:
        primary.oa_pdf_url = secondary.oa_pdf_url
    if not primary.content_license and secondary.content_license:
        primary.content_license = secondary.content_license
    if secondary.jats_xml_available:
        primary.jats_xml_available = True
        primary.jats_xml_url = primary.jats_xml_url or secondary.jats_xml_url
    if not primary.vor_doi and secondary.vor_doi:
        primary.vor_doi = secondary.vor_doi
        if primary.is_preprint and primary.vor_doi != primary.doi:
            primary.vor_status = "superseded_by_vor"
    if secondary.retraction_status == "retracted":
        primary.retraction_status = "retracted"
        primary.retraction_reason = secondary.retraction_reason or primary.retraction_reason
    elif (
        secondary.retraction_status == "expression_of_concern"
        and primary.retraction_status != "retracted"
    ):
        primary.retraction_status = "expression_of_concern"
        primary.retraction_reason = secondary.retraction_reason or primary.retraction_reason
    for ref_doi in secondary.referenced_dois:
        if ref_doi not in primary.referenced_dois:
            primary.referenced_dois.append(ref_doi)
    for ref_oa in secondary.referenced_openalex_ids:
        if ref_oa not in primary.referenced_openalex_ids:
            primary.referenced_openalex_ids.append(ref_oa)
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


def _deduplicate_provider_records_with_hits(
    records: list[ProviderRecord],
    *,
    existing_citekeys: set[str] | None = None,
) -> list[tuple[SourceRecord, list[AuthoritySource]]]:
    """Deduplicate multi-provider candidates while preserving raw hit provenance per unique item."""
    merged: list[tuple[ProviderRecord, list[AuthoritySource], list[AuthoritySource]]] = []

    for rec in records:
        matched_idx: int | None = None
        for idx, (existing, _, _) in enumerate(merged):
            if rec.doi and existing.doi and rec.doi == existing.doi:
                matched_idx = idx
                break
            if (
                rec.arxiv_id
                and existing.arxiv_id
                and rec.arxiv_id.lower() == existing.arxiv_id.lower()
            ):
                matched_idx = idx
                break
            if rec.openalex_id and existing.openalex_id and rec.openalex_id == existing.openalex_id:
                matched_idx = idx
                break
            years_ok = (
                rec.year is None
                or existing.year is None
                or abs(rec.year - existing.year) <= 1
            )
            if years_ok and text_similarity(rec.title, existing.title) >= 0.92:
                matched_idx = idx
                break

        if matched_idx is not None:
            existing, providers_seen, raw_hits = merged[matched_idx]
            _merge_provider_records(existing, rec)
            raw_hits.append(rec.provider)
            if rec.provider not in providers_seen:
                providers_seen.append(rec.provider)
        else:
            merged.append((rec, [rec.provider], [rec.provider]))

    citekeys = set(existing_citekeys or set())
    result: list[tuple[SourceRecord, list[AuthoritySource]]] = []
    seen_ids: set[str] = set()
    for rec, providers_seen, raw_hits in merged:
        sr = provider_record_to_source_record(rec, existing_citekeys=citekeys)
        if sr.source_id in seen_ids:
            sr.source_id = make_source_id(
                explicit_id=f"{sr.source_id}-{len(seen_ids) + 1}",
            )
        seen_ids.add(sr.source_id)
        sr.verification.sources_consulted = providers_seen
        result.append((sr, raw_hits))
    return result


def deduplicate_provider_records(
    records: list[ProviderRecord],
    *,
    existing_citekeys: set[str] | None = None,
) -> list[SourceRecord]:
    """Deduplicate multi-provider candidates by DOI, arXiv ID, or high title+year similarity."""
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


def search_literature(
    ws: Workspace | None,
    query: str,
    *,
    providers: Sequence[str] | None = None,
    limit: int = 20,
    save: bool = False,
    http: AcademicHttpClient | None = None,
    allow_keyless_fallback: bool = True,
) -> DiscoverySearchResult:
    """Search academic providers, deduplicate into CSL-JSON ``SourceRecord`` candidates."""
    cleaned_query = query.strip()
    if not cleaned_query:
        raise ValueError("Search query must not be empty.")

    selected, warnings = _normalize_providers(providers)
    mailto = _workspace_mailto(ws)
    cache_dir = ws.cache_dir if ws is not None else None
    own_http = http is None
    client = http or AcademicHttpClient(cache_dir=cache_dir)

    provider_record_lists: list[list[ProviderRecord]] = []
    providers_queried: list[str] = []
    providers_succeeded: list[str] = []
    provider_hits: dict[str, int] = {}

    def _run_provider(prov: str) -> bool:
        if prov in providers_queried:
            return prov in providers_succeeded
        providers_queried.append(prov)
        if prov == "openalex":
            recs, res = openalex.search_works(client, cleaned_query, limit=limit, per_page=100)
        elif prov == "crossref":
            recs, res = crossref.search_works(client, cleaned_query, limit=limit, mailto=mailto)
        elif prov == "europe_pmc":
            recs, res = europe_pmc.search_works(client, cleaned_query, limit=limit)
        elif prov == "arxiv":
            recs, res = arxiv.search_works(client, cleaned_query, limit=limit)
        else:
            return False

        if res.ok:
            providers_succeeded.append(prov)
            provider_hits[prov] = len(recs)
            provider_record_lists.append(list(recs))
            return True

        warnings.append(
            CliMessage(
                code="PROVIDER_DEGRADED",
                message=redact_secrets(
                    f"Provider '{prov}' unavailable ({res.error_message or 'request failed'}); "
                    "continuing with remaining providers."
                ),
            )
        )
        provider_hits[prov] = 0
        return False

    try:
        for prov in list(selected):
            ok = _run_provider(prov)
            # Graceful keyless degradation when explicit OpenAlex search fails without a key
            if (
                prov == "openalex"
                and not ok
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
                for fb in ZERO_KEY_PROVIDERS:
                    if fb not in selected:
                        selected.append(fb)
                        _run_provider(fb)

        existing_citekeys: set[str] = set()
        catalog = None
        if ws is not None:
            catalog = ws.load_catalog()
            existing_citekeys = {s.citekey for s in catalog.sources}

        interleaved_records = _interleave_provider_records(provider_record_lists)
        deduped_with_hits = _deduplicate_provider_records_with_hits(
            interleaved_records,
            existing_citekeys=existing_citekeys,
        )
        kept_pairs = deduped_with_hits[:limit]
        candidates = [sr for sr, _ in kept_pairs]
        limit_truncated_count = max(0, len(deduped_with_hits) - len(kept_pairs))
        raw_fetched_count = len(interleaved_records)
        true_duplicates_count = max(0, raw_fetched_count - len(deduped_with_hits))

        saved_count = 0
        if save and ws is not None and catalog is not None:
            for cand in candidates:
                existing = (
                    catalog.get_by_doi(cand.identifiers.doi)
                    if cand.identifiers.doi
                    else catalog.get_by_id(cand.source_id)
                )
                if existing is None:
                    catalog.upsert(cand)
                    saved_count += 1
            ws.save_catalog(catalog)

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

        if direction in ("both", "cited_by"):
            if oa_id:
                recs, res = openalex.get_cited_by(client, oa_id, limit=limit)
                if res.ok:
                    cited_by_records.extend(recs)
                else:
                    warnings.append(
                        CliMessage(
                            code="SNOWBALL_CITED_BY_FAILED",
                            message=redact_secrets(
                                f"OpenAlex cited_by failed for {oa_id}: {res.error_message}"
                            ),
                        )
                    )
            else:
                warnings.append(
                    CliMessage(
                        code="NO_OPENALEX_ID",
                        message=(
                            f"Cannot fetch forward citations (cited_by) for {seed.source_id} "
                            "without an OpenAlex ID or resolvable DOI."
                        ),
                    )
                )

        if direction in ("both", "references"):
            if oa_work and oa_work.referenced_openalex_ids:
                recs, res = openalex.get_works_by_ids(
                    client,
                    oa_work.referenced_openalex_ids,
                    limit=limit,
                )
                if res.ok:
                    reference_records.extend(recs)
                else:
                    warnings.append(
                        CliMessage(
                            code="OPENALEX_REFERENCES_FAILED",
                            message=redact_secrets(
                                f"OpenAlex references fetch failed: {res.error_message}"
                            ),
                        )
                    )
            if seed_doi and len(reference_records) < limit:
                cr_refs, cr_res = crossref.get_references(
                    client,
                    seed_doi,
                    limit=limit,
                    mailto=mailto,
                )
                if cr_res.ok:
                    reference_records.extend(cr_refs)
                elif not reference_records:
                    warnings.append(
                        CliMessage(
                            code="CROSSREF_REFERENCES_FAILED",
                            message=redact_secrets(
                                f"Crossref references fetch failed for {seed_doi}: "
                                f"{cr_res.error_message}"
                            ),
                        )
                    )

        combined = cited_by_records + reference_records
        existing_citekeys = {s.citekey for s in catalog.sources}
        deduped_pairs = _deduplicate_provider_records_with_hits(
            combined, existing_citekeys=existing_citekeys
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
            for cand in candidates:
                existing = (
                    catalog.get_by_doi(cand.identifiers.doi)
                    if cand.identifiers.doi
                    else catalog.get_by_id(cand.source_id)
                )
                if existing is None:
                    catalog.upsert(cand)
                    saved_count += 1
            ws.save_catalog(catalog)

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
            telemetry={"openalex": client.openalex_telemetry.to_dict()},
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


_BIB_HEADER_RE = re.compile(r"@([A-Za-z]+)\s*\{\s*([^,\s{}]+)\s*,")
_BIB_FIELD_KEY_RE = re.compile(r"\s*([A-Za-z0-9_-]+)\s*=\s*")
_BIB_KNOWN_NEXT_FIELD_RE = re.compile(
    r"\s*(?:title|author|year|journal|booktitle|school|publisher|volume|number|"
    r"pages|doi|isbn|url|abstract|month|editor|issn|note|keywords|yok_thesis_no|"
    r"language|series|address|edition|chapter|howpublished|organization|institution)"
    r"\s*=\s*(?:[\{\"\d]|[A-Za-z0-9_-])",
    re.IGNORECASE,
)
_RIS_LINE_RE = re.compile(r"^([A-Z0-9]{2})\s{1,2}-\s?(.*)$")


def _strip_bibtex_braces(val: str) -> str:
    cleaned = val.strip()
    if len(cleaned) >= 2 and (
        (cleaned[0] == "{" and cleaned[-1] == "}") or (cleaned[0] == '"' and cleaned[-1] == '"')
    ):
        cleaned = cleaned[1:-1]
    elif cleaned.startswith("{") and not cleaned.endswith("}"):
        cleaned = cleaned[1:]
    cleaned = cleaned.replace('\\"', '"')
    return re.sub(r"\s+", " ", cleaned.replace("{", "").replace("}", "")).strip()


def _parse_bibtex(text: str) -> list[dict[str, Any]]:
    """Parse BibTeX entries in linear time O(N) with unbalanced-brace recovery (BUG-15)."""
    entries: list[dict[str, Any]] = []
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
        citekey = header_match.group(2).strip()
        cursor = header_match.end()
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
            if ch == '"':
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
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
            cursor += 1

        if depth == 0:
            body = text[start_body : cursor - 1]
        else:
            malformed_braces = True
            body = text[start_body:cursor]
        pos = cursor
        if entry_type in ("comment", "preamble", "string"):
            continue

        fields: dict[str, str] = {}
        idx = 0
        body_len = len(body)
        while idx < body_len:
            while idx < body_len and body[idx] in " ,\t\r\n}":
                idx += 1
            if idx >= body_len:
                break
            key_match = _BIB_FIELD_KEY_RE.match(body, idx)
            if not key_match:
                # Skip to next comma or newline in O(1) amortized steps.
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
                        # BUG-15 recovery: unbalanced brace inside value must not swallow next field
                        malformed_braces = True
                        break
                    idx += 1
                if b_depth != 0:
                    malformed_braces = True
                raw_val = body[val_start:idx]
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
                raw_val = body[val_start:idx]
            else:
                val_start = idx
                while idx < body_len and body[idx] not in ",\r\n}":
                    idx += 1
                raw_val = body[val_start:idx]
            fields[field_name] = _strip_bibtex_braces(raw_val)
            while idx < body_len and body[idx] in " ,\t\r\n":
                idx += 1

        authors_raw = fields.get("author", "")
        authors = [
            split_author_name(part.strip())
            for part in re.split(r"\s+and\s+", authors_raw, flags=re.IGNORECASE)
            if part.strip()
        ]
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
                or fields.get("publisher")
            ),
            "volume": fields.get("volume"),
            "issue": fields.get("number"),
            "page": fields.get("pages"),
            "doi": fields.get("doi"),
            "isbn": fields.get("isbn"),
            "url": fields.get("url"),
            "abstract": fields.get("abstract"),
            "yok_thesis_no": yok_match.group(1) if yok_match else None,
        }
        if malformed_braces:
            entry_dict["parse_warning"] = "Unbalanced BibTeX braces recovered."
        entries.append(entry_dict)
    return entries


def _parse_ris(text: str) -> list[dict[str, Any]]:
    """Parse RIS entries with multiline untagged continuation support (BUG-15)."""
    entries: list[dict[str, Any]] = []
    current: dict[str, Any] = {}
    authors: list[CslAuthor] = []
    start_page: str | None = None
    end_page: str | None = None
    last_tag: str | None = None

    def flush() -> None:
        nonlocal current, authors, start_page, end_page, last_tag
        if current.get("title"):
            page = (
                f"{start_page}-{end_page}"
                if start_page and end_page and start_page != end_page
                else start_page
            )
            current["authors"] = list(authors)
            if page:
                current["page"] = page
            entries.append(current)
        current = {}
        authors = []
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
            elif last_tag == "AB":
                prev = current.get("abstract", "")
                current["abstract"] = f"{prev} {cont}".strip()
            elif last_tag in ("JO", "JF", "T2", "PB"):
                prev = current.get("venue", "")
                current["venue"] = f"{prev} {cont}".strip()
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
        elif tag in ("PY", "Y1"):
            ym = re.search(r"\b(1[89][0-9]{2}|20[0-9]{2})\b", value)
            if ym:
                current["year"] = int(ym.group(1))
        elif tag in ("JO", "JF", "T2", "PB"):
            current.setdefault("venue", value)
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
        elif tag == "AB":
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
        loaded = yaml.safe_load(text)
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
        csl_part = item.get("csl") if isinstance(item.get("csl"), dict) else item
        ids_part = item.get("identifiers") if isinstance(item.get("identifiers"), dict) else {}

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
        if year is None and isinstance(csl_part.get("issued"), dict):
            dp = csl_part["issued"].get("date-parts") or csl_part["issued"].get("date_parts")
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
    if "@" in stripped and "{" in stripped:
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
    """Import local BibTeX, RIS, or JSON metadata into catalog as ``L3_METADATA_CITED``."""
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

    catalog = ws.load_catalog()
    existing_citekeys = {s.citekey for s in catalog.sources}
    imported: list[SourceRecord] = []
    warnings: list[CliMessage] = []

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
            and raw_citekey not in existing_citekeys
        ):
            citekey = raw_citekey
            existing_citekeys.add(citekey)
        else:
            citekey = make_citekey(authors, year, title, existing=existing_citekeys)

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
        if save:
            catalog.upsert(record)
        imported.append(record)

    if save and imported:
        ws.save_catalog(catalog)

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
            f"Imported {len(imported)} local {detected.upper()} source(s) as L3_METADATA_CITED."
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
        saved_count=len(imported) if save else 0,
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
    )
