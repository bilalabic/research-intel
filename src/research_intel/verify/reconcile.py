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
import urllib.parse
from collections.abc import Sequence
from dataclasses import dataclass, field

from research_intel.core.text import norm_words, normalize_doi, text_similarity
from research_intel.discovery import arxiv, crossref, europe_pmc, openalex
from research_intel.discovery.http_client import (
    AcademicHttpClient,
    FetchResult,
    ProviderRecord,
    clean_doi_for_schema,
    get_openalex_api_key,
)
from research_intel.schemas.catalog import AuthoritySource, VorStatus
from research_intel.schemas.common import CliMessage, VerificationStatus

TITLE_MATCH_THRESHOLD = 0.90
DOI_HANDLES_API = "https://doi.org/api/handles"
_ARXIV_DOI_RE = re.compile(r"^10\.48550/arxiv\.(.+)$", re.IGNORECASE)
_ARXIV_VERSION_RE = re.compile(r"v[0-9]+$", re.IGNORECASE)


def _strip_arxiv_version(arxiv_id: str | None) -> str | None:
    if not arxiv_id:
        return None
    norm = arxiv.normalize_arxiv_id(arxiv_id) or arxiv_id.strip()
    return _ARXIV_VERSION_RE.sub("", norm).lower() if norm else None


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


def _first_author_token(rec: ProviderRecord) -> str | None:
    if not rec.authors:
        return None
    first = rec.authors[0]
    if first.family and first.family.strip():
        return first.family.strip()
    if first.literal and first.literal.strip():
        return first.literal.strip()
    return None


def _check_cross_provider_consistency(records: Sequence[ProviderRecord]) -> list[str]:
    """Cross-check retrieved provider records to prevent merging two distinct papers."""
    conflicts: list[str] = []
    n = len(records)
    for i in range(n):
        for j in range(i + 1, n):
            rec_a = records[i]
            rec_b = records[j]
            if _are_linked_preprint_vor(rec_a, rec_b):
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


def author_matches(author: str | None, record_authors: Sequence[str]) -> bool:
    """Check whether ``author`` matches an author name using Turkish-folded exact token matching."""
    if not author:
        return True
    needle_tokens = norm_words(author).split()
    if not needle_tokens:
        return True
    for raw_name in record_authors:
        name_tokens = norm_words(raw_name).split()
        if len(needle_tokens) == 1:
            if needle_tokens[0] in name_tokens:
                return True
        elif _is_subsequence(needle_tokens, name_tokens):
            return True
    return False


def doi_resolves(http: AcademicHttpClient, doi: str) -> tuple[bool | None, FetchResult]:
    """Check whether ``doi`` resolves at ``doi.org/api/handles``.

    Returns:
        - ``(True, res)`` when HTTP 200 and ``responseCode == 1``.
        - ``(False, res)`` ONLY on definite 404/410 or ``responseCode != 1`` (fabricated/dead DOI).
        - ``(None, res)`` on timeout, network, 429, or 5xx transient errors (NEVER false CONFLICT).
    """
    norm = normalize_doi(doi)
    if not norm:
        return False, FetchResult(
            status_code=400,
            payload=None,
            not_found=True,
            error_message="Empty or malformed DOI",
        )
    url = f"{DOI_HANDLES_API}/{urllib.parse.quote(norm, safe='/')}"
    res = http.get_json(url, provider="doi_org")
    if res.not_found:
        return False, res
    if res.transient_error or not res.ok or not isinstance(res.payload, dict):
        return None, res
    return res.payload.get("responseCode") == 1, res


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
) -> tuple[VorStatus, str | None, bool | None, list[CliMessage]]:
    """Determine Preprint vs Version-of-Record (VoR) status across provider records."""
    warnings: list[CliMessage] = []
    vor_doi: str | None = None
    any_preprint = False
    any_vor = False
    any_not_applicable = False
    peer_reviewed: bool | None = None

    for rec in records:
        if rec.vor_doi and rec.vor_doi != target_doi:
            vor_doi = rec.vor_doi
        if rec.is_preprint or rec.vor_status in ("preprint_only", "superseded_by_vor"):
            any_preprint = True
        if rec.vor_status == "vor" or rec.preprint_dois:
            any_vor = True
            if rec.peer_reviewed is True:
                peer_reviewed = True
        if rec.vor_status == "not_applicable":
            any_not_applicable = True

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

    if any_preprint and not any_vor:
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
    mailto: str | None = None,
    include_europe_pmc: bool = True,
) -> ReconciliationResult:
    """Reconcile a query across Crossref, OpenAlex, Europe PMC, arXiv, and ``doi.org``."""
    norm_doi = normalize_doi(doi)
    clean_title = (title or "").strip() or None
    clean_arxiv_id = arxiv.normalize_arxiv_id(arxiv_id) if arxiv_id else None
    if clean_arxiv_id is None and norm_doi:
        m_arx = _ARXIV_DOI_RE.match(norm_doi)
        if m_arx:
            clean_arxiv_id = arxiv.normalize_arxiv_id(m_arx.group(1))
    if not norm_doi and not clean_title and not clean_arxiv_id:
        raise ValueError("reconcile_source requires doi, title, or arxiv_id.")

    found: list[ProviderRecord] = []
    sources_consulted: list[AuthoritySource] = []
    rejected: list[str] = []
    warnings: list[CliMessage] = []
    has_transient = False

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
        cr_rec, cr_res = crossref.lookup_doi(http, norm_doi, mailto=mailto)
        _note_fetch("crossref", cr_res)
        if cr_rec is not None:
            found.append(cr_rec)
    elif clean_title:
        cr_list, cr_res = crossref.search_works(
            http, clean_title, limit=5, bibliographic=True, mailto=mailto
        )
        _note_fetch("crossref", cr_res)
        best = _select_best_candidate(
            cr_list, title=clean_title, year=year, author=author, rejected=rejected
        )
        if best is not None:
            found.append(best)

    # 2. OpenAlex ($0 singleton DOI lookup; search when keyed or title lookup)
    if norm_doi:
        oa_rec, oa_res = openalex.lookup_doi(http, norm_doi)
        _note_fetch("openalex", oa_res)
        if oa_rec is not None:
            found.append(oa_rec)
    elif clean_title and get_openalex_api_key() is not None:
        oa_list, oa_res = openalex.search_works(http, clean_title, limit=5, per_page=100)
        _note_fetch("openalex", oa_res)
        best = _select_best_candidate(
            oa_list, title=clean_title, year=year, author=author, rejected=rejected
        )
        if best is not None:
            found.append(best)

    # 3. Europe PMC (Zero-Key Day-1 fallback / enrichment when <2 matches or title search)
    if include_europe_pmc and (len(found) < 2 or not norm_doi):
        if norm_doi:
            epmc_rec, epmc_res = europe_pmc.lookup_doi(http, norm_doi)
            _note_fetch("europe_pmc", epmc_res)
            if epmc_rec is not None:
                found.append(epmc_rec)
        elif clean_title:
            epmc_list, epmc_res = europe_pmc.search_works(http, clean_title, limit=5)
            _note_fetch("europe_pmc", epmc_res)
            best = _select_best_candidate(
                epmc_list, title=clean_title, year=year, author=author, rejected=rejected
            )
            if best is not None:
                found.append(best)

    # 3b. Deterministic arXiv lookup when arxiv_id (or 10.48550/arXiv.* DOI) is present
    if clean_arxiv_id:
        arx_rec, arx_res = arxiv.lookup_arxiv_id(http, clean_arxiv_id)
        _note_fetch("arxiv", arx_res)
        if arx_rec is not None:
            found.append(arx_rec)

    # 4. Compare retrieved records against reference query and resolve DOI via doi.org
    issues: list[str] = []
    agreeing: list[AuthoritySource] = []
    ref_title = clean_title or (found[0].title if found else None)
    similarity_scores: list[float] = []

    resolved_cache: dict[str, bool | None] = {}
    doi_transient = False

    def _check_doi_handle(candidate_doi: str) -> bool | None:
        nonlocal doi_transient, has_transient
        if candidate_doi not in resolved_cache:
            resolved, handle_res = doi_resolves(http, candidate_doi)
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

    for rec in found:
        ok = True
        sim = text_similarity(rec.title, ref_title) if ref_title else 1.0
        similarity_scores.append(sim)
        if ref_title and sim < TITLE_MATCH_THRESHOLD:
            issues.append(
                f"{rec.provider}: title mismatch "
                f"(similarity={sim:.2f} < {TITLE_MATCH_THRESHOLD:.2f})"
            )
            ok = False
        if year is not None and rec.year is not None and abs(rec.year - year) > 1:
            issues.append(f"{rec.provider}: year {rec.year} != {year}")
            ok = False
        if author and rec.authors and not author_matches(author, rec.author_display_names()):
            issues.append(f"{rec.provider}: author {author!r} not in author list")
            ok = False
        if norm_doi and rec.doi and rec.doi != norm_doi:
            issues.append(f"{rec.provider}: DOI {rec.doi} != {norm_doi}")
            ok = False

        rec_doi = clean_doi_for_schema(rec.doi)
        if rec_doi:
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
        cross_conflicts = _check_cross_provider_consistency(found)
        for msg in cross_conflicts:
            if msg not in issues:
                issues.append(msg)

    # 5. Preprint -> VoR detection
    canonical = _merge_canonical(found)
    target_doi_final = norm_doi or (canonical.doi if canonical else None)
    vor_status, vor_doi, peer_reviewed, vor_warnings = _resolve_preprint_vor(
        found, target_doi_final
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
