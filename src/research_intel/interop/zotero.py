"""Zotero Local API (7-9 read-only, 10+ write) & Better BibTeX CSL-JSON interoperability.

Implements ADR-008 & ADR-010 researcher tool interoperability with strict security and
epistemic-honesty guarantees:
- **SSRF-safe localhost guard:** connects ONLY to explicit loopback hosts (``localhost``,
  ``127.0.0.1``, ``::1``) unless ``allow_non_loopback=True`` is explicitly passed; disables
  HTTP redirect following and rejects embedded URL credentials.
- **Honest Tiered Evidence:** maps imported items to ``L2_ABSTRACT_ONLY`` when an abstract is
  present, else ``L3_METADATA_CITED`` with explicit ``UserAttestation``; NEVER fabricates
  ``L1_FULLTEXT_SPAN`` and NEVER skips Layer A verification or retraction checks
  (``verification.status=UNVERIFIED``, ``retraction_status="unchecked"``).
- **Fail-closed Zotero 10+ writes:** ``push_to_zotero`` refuses to transmit without
  ``confirm_write=True`` (``ExitCode.USAGE_ERROR``) and handles Zotero 7-9 HTTP ``405``
  read-only responses with actionable remediation.
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import httpx
from pydantic import SecretStr

from research_intel import __version__
from research_intel.core.io_utils import read_text_utf8, sha256_bytes, sha256_file
from research_intel.core.provenance import record_event
from research_intel.core.security import (
    is_mocked_httpx_client,
    redact_secrets,
    sanitize_url,
    validate_public_http_url,
)
from research_intel.core.text import normalize_doi
from research_intel.core.workspace import Workspace
from research_intel.discovery.http_client import (
    clean_doi_for_schema,
    clean_openalex_id,
    clean_pmcid,
    clean_pmid,
    make_citekey,
    make_source_id,
    split_author_name,
)
from research_intel.export.bib_csl import extract_year, is_source_blocked
from research_intel.schemas.catalog import (
    AttestationReason,
    CslAuthor,
    CslIssued,
    CslItem,
    CslType,
    SourceCatalog,
    SourceFiles,
    SourceIdentifiers,
    SourceRecord,
    SourceVerification,
    UserAttestation,
)
from research_intel.schemas.common import CliMessage, EvidenceTier, ExitCode, VerificationStatus

DEFAULT_ZOTERO_BASE_URL = "http://localhost:23119/api/users/0/items"
DEFAULT_ZOTERO_TIMEOUT = 15.0
_USER_AGENT = f"research-intel/{__version__} (zotero-local-interop)"

_CITEKEY_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_:-]{2,64}$")
_COLLECTION_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_ZOTERO_ITEM_URI_RE = re.compile(r"/items/([A-Za-z0-9]{4,32})(?:[/?#]|$)")
_YEAR_RE = re.compile(r"\b(1[5-9]\d{2}|20\d{2}|21\d{2})\b")

_ZOTERO_SKIP_ITEM_TYPES: frozenset[str] = frozenset({"attachment", "note", "annotation"})

_ZOTERO_TO_CSL_TYPE: dict[str, CslType] = {
    "journalarticle": "article-journal",
    "conferencepaper": "paper-conference",
    "book": "book",
    "booksection": "chapter",
    "thesis": "thesis",
    "report": "report",
    "dataset": "dataset",
    "computerprogram": "software",
    "statute": "legislation",
    "bill": "legislation",
    "case": "legislation",
    "standard": "standard",
    "webpage": "webpage",
    "blogpost": "webpage",
    "forumpost": "webpage",
    "preprint": "article",
    "manuscript": "article",
    "magazinearticle": "article",
    "newspaperarticle": "article",
    "document": "article",
}

_CSL_TYPE_ALIASES: dict[str, CslType] = {
    "article-journal": "article-journal",
    "paper-conference": "paper-conference",
    "article": "article",
    "article-magazine": "article",
    "article-newspaper": "article",
    "manuscript": "article",
    "book": "book",
    "chapter": "chapter",
    "entry-encyclopedia": "chapter",
    "entry-dictionary": "chapter",
    "thesis": "thesis",
    "report": "report",
    "dataset": "dataset",
    "software": "software",
    "legislation": "legislation",
    "bill": "legislation",
    "legal_case": "legislation",
    "standard": "standard",
    "webpage": "webpage",
    "post-weblog": "webpage",
    "post": "webpage",
}

_CSL_TO_ZOTERO_TYPE: dict[str, str] = {
    "article-journal": "journalArticle",
    "paper-conference": "conferencePaper",
    "article": "document",
    "book": "book",
    "chapter": "bookSection",
    "thesis": "thesis",
    "report": "report",
    "dataset": "dataset",
    "software": "computerProgram",
    "legislation": "statute",
    "standard": "standard",
    "webpage": "webpage",
}


class ZoteroSecurityError(ValueError):
    """Raised when a Zotero endpoint fails loopback/SSRF validation."""


MAX_ZOTERO_RESPONSE_BYTES: int = 25 * 1024 * 1024  # 25 MiB response cap


@dataclass
class ZoteroPullResult:
    """Structured result of ``pull_from_zotero``."""

    ok: bool
    exit_code: ExitCode
    endpoint: str
    records: list[SourceRecord] = field(default_factory=list)
    new_count: int = 0
    saved_count: int = 0
    duplicates_skipped: int = 0
    skipped_items: int = 0
    status_code: int | None = None
    warnings: list[CliMessage] = field(default_factory=list)
    errors: list[CliMessage] = field(default_factory=list)
    provenance_event_id: str | None = None


@dataclass
class ZoteroPushResult:
    """Structured result of ``push_to_zotero``."""

    ok: bool
    exit_code: ExitCode
    endpoint: str
    pushed_count: int = 0
    skipped_blocked_count: int = 0
    failed_count: int = 0
    status_code: int | None = None
    pushed_source_ids: list[str] = field(default_factory=list)
    warnings: list[CliMessage] = field(default_factory=list)
    errors: list[CliMessage] = field(default_factory=list)
    provenance_event_id: str | None = None


@dataclass
class BbtImportResult:
    """Structured result of ``import_better_bibtex_csl``."""

    ok: bool
    exit_code: ExitCode
    input_path: str
    records: list[SourceRecord] = field(default_factory=list)
    new_count: int = 0
    saved_count: int = 0
    duplicates_skipped: int = 0
    skipped_items: int = 0
    warnings: list[CliMessage] = field(default_factory=list)
    errors: list[CliMessage] = field(default_factory=list)
    provenance_event_id: str | None = None


def _is_loopback_host(hostname: str) -> bool:
    cleaned = hostname.strip().lower().rstrip(".")
    if cleaned == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(cleaned)
    except ValueError:
        return False
    return ip.is_loopback


def validate_zotero_url(
    url: str,
    *,
    allow_non_loopback: bool = False,
) -> str:
    """Validate that a Zotero URL targets an explicit loopback host (SSRF guard)."""
    raw = (url or "").strip()
    if not raw:
        raise ZoteroSecurityError("Zotero base URL must not be empty.")
    parts = urllib.parse.urlsplit(raw)
    if parts.scheme.lower() not in {"http", "https"}:
        raise ZoteroSecurityError(
            f"Unsupported URL scheme {parts.scheme!r}; only 'http' or 'https' is allowed."
        )
    if parts.username is not None or parts.password is not None:
        raise ZoteroSecurityError(
            "Embedded credentials in Zotero URL are rejected; pass API keys via header/env only."
        )
    host = parts.hostname
    if not host:
        raise ZoteroSecurityError(f"Zotero URL is missing a valid hostname: {sanitize_url(raw)!r}")
    if not allow_non_loopback and not _is_loopback_host(host):
        raise ZoteroSecurityError(
            f"SSRF guard rejected non-loopback Zotero host {host!r}; only localhost, 127.0.0.1, "
            "or ::1 is allowed unless allow_non_loopback=True is explicitly specified."
        )
    return raw


def _read_bounded_response(
    http_client: httpx.Client,
    method: str,
    url: str,
    *,
    params: dict[str, Any] | None = None,
    json_payload: Any = None,
    headers: dict[str, str] | None = None,
    max_bytes: int = MAX_ZOTERO_RESPONSE_BYTES,
) -> tuple[int, bytes]:
    kwargs: dict[str, Any] = {"follow_redirects": False}
    if params is not None:
        kwargs["params"] = params
    if json_payload is not None:
        kwargs["json"] = json_payload
    if headers is not None:
        kwargs["headers"] = headers
    with http_client.stream(method, url, **kwargs) as resp:
        chunks: list[bytes] = []
        total = 0
        for chunk in resp.iter_bytes():
            total += len(chunk)
            if total > max_bytes:
                raise ValueError(
                    f"Zotero response exceeded maximum allowed size ({max_bytes} bytes)."
                )
            chunks.append(chunk)
        return resp.status_code, b"".join(chunks)


def _resolve_zotero_items_endpoint(
    base_url: str,
    *,
    collection_key: str | None = None,
    allow_non_loopback: bool = False,
) -> str:
    """Resolve Zotero local API items or collection-items endpoint safely."""
    validated = validate_zotero_url(base_url, allow_non_loopback=allow_non_loopback)
    if collection_key is not None:
        key = collection_key.strip()
        if not key or not _COLLECTION_KEY_RE.match(key):
            raise ValueError(
                f"Invalid Zotero collection_key {collection_key!r}; expected alphanumeric key."
            )
    else:
        key = None

    parts = urllib.parse.urlsplit(validated)
    path = parts.path.rstrip("/")

    if key is not None:
        if path.endswith("/items"):
            prefix = path[: -len("/items")]
            new_path = f"{prefix}/collections/{key}/items"
        elif path.endswith("/api"):
            new_path = f"{path}/users/0/collections/{key}/items"
        elif not path:
            new_path = f"/api/users/0/collections/{key}/items"
        elif "/collections/" in path:
            new_path = f"{path}/items"
        else:
            new_path = f"{path}/collections/{key}/items"
    else:
        if path.endswith("/items"):
            new_path = path
        elif path.endswith("/api"):
            new_path = f"{path}/users/0/items"
        elif not path:
            new_path = "/api/users/0/items"
        else:
            new_path = f"{path}/items"

    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, new_path, "", ""))


def _get_zotero_api_key(explicit_key: SecretStr | str | None = None) -> SecretStr | None:
    if isinstance(explicit_key, SecretStr):
        val = explicit_key.get_secret_value().strip()
        return SecretStr(val) if val else None
    if isinstance(explicit_key, str) and explicit_key.strip():
        return SecretStr(explicit_key.strip())
    env_val = (os.environ.get("ZOTERO_API_KEY") or "").strip()
    return SecretStr(env_val) if env_val else None


def _normalize_csl_type(raw_type: Any, *, is_zotero_native: bool = False) -> CslType:
    if not raw_type:
        return "article"
    cleaned = str(raw_type).strip()
    if is_zotero_native:
        return _ZOTERO_TO_CSL_TYPE.get(cleaned.lower(), "article")
    if cleaned in _CSL_TYPE_ALIASES:
        return _CSL_TYPE_ALIASES[cleaned]
    return _ZOTERO_TO_CSL_TYPE.get(cleaned.lower(), "article")


def _extract_year_from_any(value: Any) -> int | None:
    if isinstance(value, int) and 1000 <= value <= 2999:
        return value
    if isinstance(value, str):
        m = _YEAR_RE.search(value)
        if m:
            return int(m.group(1))
        return None
    if isinstance(value, dict):
        dp = value.get("date-parts") or value.get("date_parts")
        if isinstance(dp, list) and dp:
            first = dp[0]
            if isinstance(first, list) and first:
                try:
                    yr = int(str(first[0]).strip())
                    if 1000 <= yr <= 2999:
                        return yr
                except ValueError:
                    pass
        for key in ("raw", "literal", "year"):
            yr = _extract_year_from_any(value.get(key))
            if yr is not None:
                return yr
    return None


def _parse_csl_authors(raw_authors: Any) -> list[CslAuthor]:
    if not isinstance(raw_authors, list):
        return []
    authors: list[CslAuthor] = []
    for entry in raw_authors:
        if isinstance(entry, CslAuthor):
            authors.append(entry)
        elif isinstance(entry, dict):
            family = (entry.get("family") or "").strip() or None
            given = (entry.get("given") or "").strip() or None
            particle = (entry.get("non-dropping-particle") or "").strip()
            if particle and family:
                family = f"{particle} {family}"
            literal = (entry.get("literal") or entry.get("name") or "").strip() or None
            if family or given or literal:
                authors.append(CslAuthor(family=family, given=given, literal=literal))
        elif isinstance(entry, str) and entry.strip():
            authors.append(split_author_name(entry))
    return authors


def _parse_zotero_creators(raw_creators: Any) -> list[CslAuthor]:
    if not isinstance(raw_creators, list):
        return []
    preferred: list[dict[str, Any]] = [
        c for c in raw_creators if isinstance(c, dict) and c.get("creatorType") == "author"
    ]
    chosen = preferred or [c for c in raw_creators if isinstance(c, dict)]
    authors: list[CslAuthor] = []
    for creator in chosen:
        last = (creator.get("lastName") or "").strip() or None
        first = (creator.get("firstName") or "").strip() or None
        name = (creator.get("name") or "").strip() or None
        if last or first:
            authors.append(CslAuthor(family=last, given=first))
        elif name:
            authors.append(CslAuthor(literal=name))
    return authors


def _parse_extra_fields(extra: str | None) -> dict[str, str]:
    parsed: dict[str, str] = {}
    if not extra:
        return parsed
    for line in str(extra).splitlines():
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        key = k.strip().lower()
        val = v.strip()
        if key and val and key not in parsed:
            parsed[key] = val
    return parsed


def _infer_attestation_reason(csl_type: CslType) -> AttestationReason:
    if csl_type == "thesis":
        return "yok_thesis_awaiting_pdf"
    if csl_type == "book":
        return "printed_book"
    if csl_type in ("legislation", "standard"):
        return "legal_or_technical_standard"
    if csl_type == "report":
        return "institutional_report"
    return "paywalled_paper"


def _extract_zotero_key(raw: dict[str, Any]) -> str | None:
    for key_field in ("key", "zotero_item_key"):
        val = raw.get(key_field)
        if isinstance(val, str) and val.strip():
            return val.strip()
    data = raw.get("data")
    if isinstance(data, dict) and isinstance(data.get("key"), str) and data["key"].strip():
        return data["key"].strip()
    raw_id = raw.get("id")
    if isinstance(raw_id, str):
        m = _ZOTERO_ITEM_URI_RE.search(raw_id)
        if m:
            return m.group(1)
    return None


def _normalize_tags(raw_tags: Any, *, origin_tag: str) -> list[str]:
    tags: list[str] = []
    if isinstance(raw_tags, list):
        for item in raw_tags:
            if isinstance(item, dict) and isinstance(item.get("tag"), str):
                candidate = item["tag"].strip()
            elif isinstance(item, str):
                candidate = item.strip()
            else:
                candidate = ""
            if candidate and candidate not in tags:
                tags.append(candidate)
    elif isinstance(raw_tags, str):
        for part in re.split(r"[;,]", raw_tags):
            candidate = part.strip()
            if candidate and candidate not in tags:
                tags.append(candidate)
    if origin_tag not in tags:
        tags.append(origin_tag)
    return tags


def _normalize_raw_item(raw: dict[str, Any]) -> dict[str, Any] | None:
    """Normalize either a CSL-JSON item or a Zotero v3 JSON item into an intermediate dict."""
    # Detect Zotero native v3 item shape (either wrapper {"key", "data": {...}} or flat itemType)
    is_native = isinstance(raw.get("data"), dict) or "itemType" in raw
    if is_native:
        data = raw["data"] if isinstance(raw.get("data"), dict) else raw
        item_type = str(data.get("itemType") or "").strip()
        if item_type.lower() in _ZOTERO_SKIP_ITEM_TYPES:
            return None
        extra_map = _parse_extra_fields(data.get("extra"))
        title = str(data.get("title") or "").strip()
        authors = _parse_zotero_creators(data.get("creators"))
        year = _extract_year_from_any(data.get("date"))
        venue = (
            data.get("publicationTitle")
            or data.get("proceedingsTitle")
            or data.get("conferenceName")
            or data.get("bookTitle")
            or data.get("university")
            or data.get("institution")
            or data.get("publisher")
        )
        raw_citekey = extra_map.get("citation key") or raw.get("citation-key")
        return {
            "title": title,
            "csl_type": _normalize_csl_type(item_type, is_zotero_native=True),
            "authors": authors,
            "year": year,
            "venue": str(venue).strip() if venue else None,
            "volume": data.get("volume") or None,
            "issue": data.get("issue") or None,
            "page": data.get("pages") or None,
            "doi": data.get("DOI") or extra_map.get("doi"),
            "isbn": data.get("ISBN") or None,
            "url": data.get("url") or None,
            "language": data.get("language") or None,
            "abstract": str(data.get("abstractNote") or "").strip() or None,
            "pmid": extra_map.get("pmid"),
            "pmcid": extra_map.get("pmcid"),
            "arxiv_id": extra_map.get("arxiv"),
            "openalex_id": extra_map.get("openalex"),
            "zotero_key": _extract_zotero_key(raw),
            "raw_citekey": raw_citekey,
            "raw_tags": data.get("tags"),
        }

    # Standard CSL-JSON / Better BibTeX CSL-JSON shape
    csl_type_raw = str(raw.get("type") or "").strip()
    if csl_type_raw.lower() in _ZOTERO_SKIP_ITEM_TYPES:
        return None
    title = str(raw.get("title") or "").strip()
    authors = _parse_csl_authors(raw.get("author"))
    year = _extract_year_from_any(raw.get("issued")) or _extract_year_from_any(raw.get("year"))
    venue = raw.get("container-title") or raw.get("container_title") or raw.get("publisher")
    raw_citekey = raw.get("citation-key") or raw.get("citation_key") or raw.get("id")
    extra_map = _parse_extra_fields(raw.get("note"))
    return {
        "title": title,
        "csl_type": _normalize_csl_type(csl_type_raw, is_zotero_native=False),
        "authors": authors,
        "year": year,
        "venue": str(venue).strip() if venue else None,
        "volume": raw.get("volume") or None,
        "issue": raw.get("issue") or None,
        "page": raw.get("page") or None,
        "doi": raw.get("DOI") or raw.get("doi") or extra_map.get("doi"),
        "isbn": raw.get("ISBN") or raw.get("isbn") or None,
        "url": raw.get("URL") or raw.get("url") or None,
        "language": raw.get("language") or None,
        "abstract": str(raw.get("abstract") or "").strip() or None,
        "pmid": raw.get("PMID") or extra_map.get("pmid"),
        "pmcid": raw.get("PMCID") or extra_map.get("pmcid"),
        "arxiv_id": extra_map.get("arxiv"),
        "openalex_id": extra_map.get("openalex"),
        "zotero_key": _extract_zotero_key(raw),
        "raw_citekey": raw_citekey,
        "raw_tags": raw.get("keyword") or raw.get("keywords") or raw.get("tags"),
    }


def _build_honest_source_record(
    norm: dict[str, Any],
    *,
    existing_citekeys: set[str],
    origin_tag: str,
    attested_by: str,
    attestation_note: str,
) -> SourceRecord:
    """Convert normalized Zotero/BBT metadata into an epistemically honest ``SourceRecord``.

    Invariants:
    - Abstract present -> ``L2_ABSTRACT_ONLY``
    - Abstract absent  -> ``L3_METADATA_CITED`` with explicit ``UserAttestation``
    - NEVER fabricates ``L1_FULLTEXT_SPAN``
    - NEVER skips Layer A verification or retraction checks:
      ``verification.status = VerificationStatus.UNVERIFIED``,
      ``verification.retraction_status = "unchecked"``,
      ``lifecycle_status = "candidate"``.
    """
    title: str = norm["title"]
    authors: list[CslAuthor] = norm["authors"]
    year: int | None = norm["year"]
    csl_type: CslType = norm["csl_type"]
    doi = clean_doi_for_schema(norm.get("doi"))
    abstract: str | None = norm.get("abstract")
    zotero_key: str | None = norm.get("zotero_key")

    first_author = (
        (authors[0].family or authors[0].literal or authors[0].given) if authors else None
    )
    source_id = make_source_id(
        doi=doi,
        arxiv_id=norm.get("arxiv_id"),
        openalex_id=clean_openalex_id(norm.get("openalex_id")),
        title=title,
        year=year,
        first_author=first_author,
    )

    raw_ck = norm.get("raw_citekey")
    if (
        isinstance(raw_ck, str)
        and _CITEKEY_RE.match(raw_ck.strip())
        and raw_ck.strip() not in existing_citekeys
    ):
        citekey = raw_ck.strip()
        existing_citekeys.add(citekey)
    else:
        citekey = make_citekey(authors, year, title, existing=existing_citekeys)

    if abstract:
        evidence_tier = EvidenceTier.L2_ABSTRACT_ONLY
        attestation: UserAttestation | None = None
    else:
        evidence_tier = EvidenceTier.L3_METADATA_CITED
        attestation = UserAttestation(
            attested_by=attested_by,
            reason=_infer_attestation_reason(csl_type),
            notes=redact_secrets(attestation_note)[:500],
        )

    vor_status: Literal["not_applicable", "unknown"] = (
        "not_applicable"
        if csl_type in ("book", "thesis", "legislation", "standard", "report")
        else "unknown"
    )

    return SourceRecord(
        source_id=source_id,
        citekey=citekey,
        csl=CslItem(
            id=citekey,
            type=csl_type,
            title=title,
            author=authors or None,
            issued=CslIssued(date_parts=[[year]]) if year else None,
            container_title=norm.get("venue"),
            volume=norm.get("volume"),
            issue=norm.get("issue"),
            page=norm.get("page"),
            DOI=doi,
            ISBN=norm.get("isbn"),
            URL=norm.get("url"),
            language=norm.get("language"),
            abstract=abstract,
        ),
        identifiers=SourceIdentifiers(
            doi=doi,
            openalex_id=clean_openalex_id(norm.get("openalex_id")),
            pmid=clean_pmid(norm.get("pmid")),
            pmcid=clean_pmcid(norm.get("pmcid")),
            arxiv_id=norm.get("arxiv_id"),
            isbn=norm.get("isbn"),
            zotero_item_key=zotero_key,
        ),
        evidence_tier=evidence_tier,
        user_attestation=attestation,
        lifecycle_status="candidate",
        verification=SourceVerification(
            status=VerificationStatus.UNVERIFIED,
            retraction_status="unchecked",
            vor_status=vor_status,
            sources_consulted=[],
            issues=["pending_layer_a_verification"],
        ),
        files=SourceFiles(ingest_method="zotero_sync"),
        tags=_normalize_tags(norm.get("raw_tags"), origin_tag=origin_tag),
    )


def _extract_item_list(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if isinstance(payload, dict):
        if isinstance(payload.get("items"), list):
            return [item for item in payload["items"] if isinstance(item, dict)]
        if "title" in payload or isinstance(payload.get("data"), dict):
            return [payload]
    raise ValueError(
        "Expected a JSON array of items or an object containing an 'items' array."
    )


def _ingest_raw_items(
    ws: Workspace,
    raw_items: list[dict[str, Any]],
    *,
    origin_tag: str,
    attested_by: str,
    attestation_note: str,
    save: bool,
) -> tuple[list[SourceRecord], int, int, int, int, list[CliMessage]]:
    """Normalize, deduplicate, and optionally persist Zotero/BBT items into the catalog."""
    catalog: SourceCatalog = ws.load_catalog()
    existing_citekeys: set[str] = {s.citekey for s in catalog.sources}
    existing_dois: set[str] = {
        norm
        for s in catalog.sources
        if (norm := normalize_doi(s.identifiers.doi or s.csl.DOI))
    }
    existing_ids: set[str] = {s.source_id for s in catalog.sources}
    existing_zkeys: set[str] = {
        s.identifiers.zotero_item_key for s in catalog.sources if s.identifiers.zotero_item_key
    }

    batch_dois: set[str] = set()
    batch_ids: set[str] = set()
    batch_zkeys: set[str] = set()

    records: list[SourceRecord] = []
    warnings: list[CliMessage] = []
    new_count = 0
    saved_count = 0
    duplicates_skipped = 0
    skipped_items = 0

    for raw in raw_items:
        norm = _normalize_raw_item(raw)
        if norm is None:
            skipped_items += 1
            continue
        if not norm["title"]:
            skipped_items += 1
            warnings.append(
                CliMessage(
                    code="SKIPPED_UNTITLED_ITEM",
                    message="Skipped Zotero/Better BibTeX entry with empty title.",
                )
            )
            continue

        candidate = _build_honest_source_record(
            norm,
            existing_citekeys=existing_citekeys,
            origin_tag=origin_tag,
            attested_by=attested_by,
            attestation_note=attestation_note,
        )
        cand_doi = normalize_doi(candidate.identifiers.doi or candidate.csl.DOI)
        cand_zkey = candidate.identifiers.zotero_item_key

        # Deduplicate within the incoming batch first
        if (
            (cand_doi and cand_doi in batch_dois)
            or candidate.source_id in batch_ids
            or (cand_zkey and cand_zkey in batch_zkeys)
        ):
            duplicates_skipped += 1
            continue

        if cand_doi:
            batch_dois.add(cand_doi)
        batch_ids.add(candidate.source_id)
        if cand_zkey:
            batch_zkeys.add(cand_zkey)

        # Deduplicate against existing catalog (never overwrite verified/retracted records)
        in_catalog = (
            (cand_doi is not None and cand_doi in existing_dois)
            or candidate.source_id in existing_ids
            or (cand_zkey is not None and cand_zkey in existing_zkeys)
        )
        if in_catalog:
            duplicates_skipped += 1
            continue

        records.append(candidate)
        new_count += 1
        if save:
            catalog.upsert(candidate)
            if cand_doi:
                existing_dois.add(cand_doi)
            existing_ids.add(candidate.source_id)
            if cand_zkey:
                existing_zkeys.add(cand_zkey)
            saved_count += 1

    if save and saved_count > 0:
        ws.save_catalog(catalog)

    if records:
        warnings.append(
            CliMessage(
                code="LAYER_A_VERIFICATION_REQUIRED",
                message=(
                    f"{len(records)} imported record(s) have verification.status='unverified' "
                    "and retraction_status='unchecked'; Layer A verification was not skipped."
                ),
                remediation="Run 'ri verify catalog' before citing or exporting these sources.",
            )
        )

    return records, new_count, saved_count, duplicates_skipped, skipped_items, warnings


def pull_from_zotero(
    ws: Workspace,
    *,
    base_url: str = DEFAULT_ZOTERO_BASE_URL,
    collection_key: str | None = None,
    save: bool = False,
    allow_non_loopback: bool = False,
    attested_by: str = "researcher",
    timeout: float = DEFAULT_ZOTERO_TIMEOUT,
    client: httpx.Client | None = None,
) -> ZoteroPullResult:
    """Pull bibliographic items from Zotero 7-9+ read-only Local API into honest SourceRecords.

    Connects strictly to loopback hosts unless ``allow_non_loopback=True`` is explicitly set.
    """
    endpoint = _resolve_zotero_items_endpoint(
        base_url,
        collection_key=collection_key,
        allow_non_loopback=allow_non_loopback,
    )
    clean_endpoint = sanitize_url(endpoint)

    own_client = client is None
    http_client = client or httpx.Client(
        timeout=timeout,
        follow_redirects=False,
        headers={"User-Agent": _USER_AGENT, "Zotero-API-Version": "3"},
    )
    try:
        try:
            status, raw_body = _read_bounded_response(
                http_client,
                "GET",
                endpoint,
                params={"format": "csljson"},
            )
        except ValueError as exc:
            return ZoteroPullResult(
                ok=False,
                exit_code=ExitCode.ERROR,
                endpoint=clean_endpoint,
                errors=[
                    CliMessage(
                        code="ZOTERO_RESPONSE_TOO_LARGE",
                        message=redact_secrets(str(exc)),
                    )
                ],
            )
        except (httpx.TimeoutException, httpx.TransportError, OSError) as exc:
            safe_err = redact_secrets(f"{type(exc).__name__}: {exc}")
            return ZoteroPullResult(
                ok=False,
                exit_code=ExitCode.TRANSIENT_ERROR,
                endpoint=clean_endpoint,
                errors=[
                    CliMessage(
                        code="ZOTERO_UNREACHABLE",
                        message=f"Could not connect to Zotero local API at {clean_endpoint}: "
                        f"{safe_err}",
                        remediation=(
                            "Start Zotero Desktop and enable Settings -> Advanced -> 'Allow "
                            "other applications on this computer to communicate with Zotero'."
                        ),
                    )
                ],
            )
    finally:
        if own_client:
            http_client.close()

    if 300 <= status < 400:
        return ZoteroPullResult(
            ok=False,
            exit_code=ExitCode.ERROR,
            endpoint=clean_endpoint,
            status_code=status,
            errors=[
                CliMessage(
                    code="ZOTERO_REDIRECT_BLOCKED",
                    message=(
                        f"Zotero endpoint returned HTTP {status} redirect; redirects are "
                        "disabled for SSRF safety."
                    ),
                )
            ],
        )
    if status == 403:
        return ZoteroPullResult(
            ok=False,
            exit_code=ExitCode.ERROR,
            endpoint=clean_endpoint,
            status_code=status,
            errors=[
                CliMessage(
                    code="ZOTERO_LOCAL_API_DISABLED",
                    message="Zotero local API returned HTTP 403 Forbidden.",
                    remediation=(
                        "Enable local API access in Zotero Settings -> Advanced -> "
                        "'Allow other applications on this computer to communicate with Zotero'."
                    ),
                )
            ],
        )
    if status == 404:
        return ZoteroPullResult(
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            endpoint=clean_endpoint,
            status_code=status,
            errors=[
                CliMessage(
                    code="ZOTERO_NOT_FOUND",
                    message=f"Zotero endpoint not found (HTTP 404): {clean_endpoint}",
                    remediation="Verify the --collection key and Zotero local API --base-url.",
                )
            ],
        )
    if status >= 500:
        return ZoteroPullResult(
            ok=False,
            exit_code=ExitCode.TRANSIENT_ERROR,
            endpoint=clean_endpoint,
            status_code=status,
            errors=[
                CliMessage(
                    code="ZOTERO_SERVER_ERROR",
                    message=f"Zotero local API returned HTTP {status}.",
                )
            ],
        )
    if status < 200 or status >= 300:
        return ZoteroPullResult(
            ok=False,
            exit_code=ExitCode.ERROR,
            endpoint=clean_endpoint,
            status_code=status,
            errors=[
                CliMessage(
                    code="ZOTERO_HTTP_ERROR",
                    message=f"Zotero local API returned unexpected HTTP {status}.",
                )
            ],
        )

    try:
        payload = json.loads(raw_body.decode("utf-8", errors="replace"))
        raw_items = _extract_item_list(payload)
    except (json.JSONDecodeError, ValueError) as exc:
        return ZoteroPullResult(
            ok=False,
            exit_code=ExitCode.ERROR,
            endpoint=clean_endpoint,
            status_code=status,
            errors=[
                CliMessage(
                    code="ZOTERO_INVALID_PAYLOAD",
                    message=f"Invalid JSON payload from Zotero local API: {exc}",
                )
            ],
        )

    records, new_count, saved_count, dup_skipped, skipped_items, warnings = _ingest_raw_items(
        ws,
        raw_items,
        origin_tag="zotero_pull",
        attested_by=attested_by,
        attestation_note=(
            "Pulled from Zotero Local API (metadata only; pending Layer A verification)"
        ),
        save=save,
    )

    param_hash = sha256_bytes(
        json.dumps(
            {
                "endpoint": clean_endpoint,
                "collection_key": collection_key,
                "save": save,
            },
            sort_keys=True,
        ).encode("utf-8")
    )
    safe_note = redact_secrets(
        f"Pulled {len(raw_items)} item(s) from Zotero local API "
        f"(new={new_count}, saved={saved_count}, duplicates_skipped={dup_skipped}, "
        f"collection={collection_key or 'library'})."
    )[:480]
    prov = record_event(
        ws,
        activity_type="api_discovery",
        tool_name="ri interop zotero-pull",
        parameters_sha256=param_hash,
        generated_entity_ids=[r.source_id for r in records] if save else [],
        llm_involved=False,
        disclosure_category="none",
        human_verified=False,
        summary_note=safe_note,
    )

    return ZoteroPullResult(
        ok=True,
        exit_code=ExitCode.OK,
        endpoint=clean_endpoint,
        records=records,
        new_count=new_count,
        saved_count=saved_count,
        duplicates_skipped=dup_skipped,
        skipped_items=skipped_items,
        status_code=status,
        warnings=warnings,
        provenance_event_id=prov.prov_id,
    )


def _source_record_to_zotero_item(rec: SourceRecord) -> dict[str, Any]:
    """Convert a verified ``SourceRecord`` to a Zotero API v3 JSON item payload."""
    creators: list[dict[str, str]] = []
    for author in rec.csl.author or []:
        if author.family or author.given:
            creators.append(
                {
                    "creatorType": "author",
                    "firstName": author.given or "",
                    "lastName": author.family or "",
                }
            )
        elif author.literal:
            creators.append({"creatorType": "author", "name": author.literal})

    extra_lines = [
        f"Citation Key: {rec.citekey}",
        f"RI-Source-ID: {rec.source_id}",
        f"RI-Evidence-Tier: {rec.evidence_tier.value}",
    ]
    item: dict[str, Any] = {
        "itemType": _CSL_TO_ZOTERO_TYPE.get(rec.csl.type, "document"),
        "title": rec.csl.title,
        "creators": creators,
        "date": extract_year(rec),
        "publicationTitle": rec.csl.container_title or "",
        "volume": str(rec.csl.volume) if rec.csl.volume is not None else "",
        "issue": str(rec.csl.issue) if rec.csl.issue is not None else "",
        "pages": rec.csl.page or "",
        "DOI": normalize_doi(rec.identifiers.doi or rec.csl.DOI) or "",
        "ISBN": rec.identifiers.isbn or rec.csl.ISBN or "",
        "url": rec.csl.URL or "",
        "language": rec.csl.language or "",
        "abstractNote": rec.csl.abstract or "",
        "tags": [{"tag": t} for t in rec.tags],
        "extra": "\n".join(extra_lines),
    }
    return item


def push_to_zotero(
    ws: Workspace,
    *,
    base_url: str = DEFAULT_ZOTERO_BASE_URL,
    confirm_write: bool = False,
    include_blocked: bool = False,
    allow_non_loopback: bool = False,
    api_key: SecretStr | str | None = None,
    timeout: float = DEFAULT_ZOTERO_TIMEOUT,
    client: httpx.Client | None = None,
) -> ZoteroPushResult:
    """Push catalog sources to Zotero 10+ local write API (fail-closed without ``confirm_write``).

    - Rejects non-loopback hosts via SSRF guard unless ``allow_non_loopback=True``.
    - Refuses to write with ``ExitCode.USAGE_ERROR`` unless ``confirm_write=True``.
    - Handles Zotero 7-9 read-only HTTP ``405 Method Not Allowed`` cleanly with remediation.
    """
    endpoint = _resolve_zotero_items_endpoint(
        base_url,
        collection_key=None,
        allow_non_loopback=allow_non_loopback,
    )
    clean_endpoint = sanitize_url(endpoint)

    if not confirm_write:
        return ZoteroPushResult(
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            endpoint=clean_endpoint,
            errors=[
                CliMessage(
                    code="WRITE_CONFIRMATION_REQUIRED",
                    message=(
                        "Zotero push modifies your local Zotero library and is fail-closed "
                        "unless explicitly confirmed."
                    ),
                    remediation=(
                        "Re-run with '--confirm-write' (requires Zotero 10+ local write API). "
                        "For Zotero 7-9 (read-only local API), use 'ri export bib' or "
                        "'ri export csl' and import offline."
                    ),
                )
            ],
        )

    catalog = ws.load_catalog()
    eligible: list[SourceRecord] = []
    skipped_blocked = 0
    for rec in catalog.sources:
        if not include_blocked and is_source_blocked(rec):
            skipped_blocked += 1
            continue
        eligible.append(rec)

    warnings: list[CliMessage] = []
    if skipped_blocked > 0:
        warnings.append(
            CliMessage(
                code="BLOCKED_SOURCES_SKIPPED",
                message=(
                    f"Skipped {skipped_blocked} blocked/unverified/retracted source(s) "
                    "from Zotero push."
                ),
            )
        )

    if not eligible:
        warnings.append(
            CliMessage(
                code="NO_ELIGIBLE_SOURCES",
                message="No eligible verified sources found in sources/catalog.json to push.",
            )
        )
        return ZoteroPushResult(
            ok=True,
            exit_code=ExitCode.OK,
            endpoint=clean_endpoint,
            pushed_count=0,
            skipped_blocked_count=skipped_blocked,
            warnings=warnings,
        )

    payload_items = [_source_record_to_zotero_item(rec) for rec in eligible]
    secret_key = _get_zotero_api_key(api_key)
    endpoint_parts = urllib.parse.urlsplit(endpoint)
    endpoint_host = endpoint_parts.hostname or ""
    if secret_key is not None and not _is_loopback_host(endpoint_host):
        if endpoint_parts.scheme.lower() != "https":
            raise ZoteroSecurityError(
                "Sending Zotero-API-Key to a non-loopback host requires HTTPS "
                "(plain HTTP remote API key transmission is blocked)."
            )
        check_dns = client is None or not is_mocked_httpx_client(client)
        try:
            validate_public_http_url(endpoint, allowed_schemes=("https",), check_dns=check_dns)
        except ValueError as exc:
            raise ZoteroSecurityError(str(exc)) from exc

    headers: dict[str, str] = {
        "User-Agent": _USER_AGENT,
        "Zotero-API-Version": "3",
        "Content-Type": "application/json",
    }
    extra_secrets: tuple[str, ...] = ()
    if secret_key is not None:
        token = secret_key.get_secret_value()
        headers["Zotero-API-Key"] = token
        extra_secrets = (token,)

    own_client = client is None
    http_client = client or httpx.Client(
        timeout=timeout,
        follow_redirects=False,
        headers={"User-Agent": _USER_AGENT},
    )
    try:
        try:
            status, raw_body = _read_bounded_response(
                http_client,
                "POST",
                endpoint,
                json_payload=payload_items,
                headers=headers,
            )
        except ValueError as exc:
            return ZoteroPushResult(
                ok=False,
                exit_code=ExitCode.ERROR,
                endpoint=clean_endpoint,
                skipped_blocked_count=skipped_blocked,
                warnings=warnings,
                errors=[
                    CliMessage(
                        code="ZOTERO_RESPONSE_TOO_LARGE",
                        message=redact_secrets(str(exc), extra_secrets=extra_secrets),
                    )
                ],
            )
        except (httpx.TimeoutException, httpx.TransportError, OSError) as exc:
            safe_err = redact_secrets(f"{type(exc).__name__}: {exc}", extra_secrets=extra_secrets)
            return ZoteroPushResult(
                ok=False,
                exit_code=ExitCode.TRANSIENT_ERROR,
                endpoint=clean_endpoint,
                skipped_blocked_count=skipped_blocked,
                warnings=warnings,
                errors=[
                    CliMessage(
                        code="ZOTERO_UNREACHABLE",
                        message=f"Could not connect to Zotero local API at {clean_endpoint}: "
                        f"{safe_err}",
                        remediation=(
                            "Ensure Zotero 10+ Desktop is running locally with Local API enabled."
                        ),
                    )
                ],
            )
    finally:
        if own_client:
            http_client.close()

    if status == 405:
        return ZoteroPushResult(
            ok=False,
            exit_code=ExitCode.ERROR,
            endpoint=clean_endpoint,
            skipped_blocked_count=skipped_blocked,
            status_code=status,
            warnings=warnings,
            errors=[
                CliMessage(
                    code="ZOTERO_READ_ONLY_API",
                    message=(
                        "Zotero local API returned HTTP 405 Method Not Allowed: Zotero 7-9 "
                        "local HTTP API is strictly read-only (GET only)."
                    ),
                    remediation=(
                        "Upgrade to Zotero 10+ and authorize a local write key via "
                        "'POST /api/local/authorize', OR export offline via "
                        "'ri export csl' / 'ri export bib' and import into Zotero."
                    ),
                )
            ],
        )

    if status in (401, 403):
        return ZoteroPushResult(
            ok=False,
            exit_code=ExitCode.ERROR,
            endpoint=clean_endpoint,
            skipped_blocked_count=skipped_blocked,
            status_code=status,
            warnings=warnings,
            errors=[
                CliMessage(
                    code="ZOTERO_WRITE_UNAUTHORIZED",
                    message=f"Zotero local write API rejected request with HTTP {status}.",
                    remediation=(
                        "Authorize local write access in Zotero 10+ via "
                        "'POST /api/local/authorize' and set ZOTERO_API_KEY."
                    ),
                )
            ],
        )

    if 300 <= status < 400:
        return ZoteroPushResult(
            ok=False,
            exit_code=ExitCode.ERROR,
            endpoint=clean_endpoint,
            skipped_blocked_count=skipped_blocked,
            status_code=status,
            warnings=warnings,
            errors=[
                CliMessage(
                    code="ZOTERO_REDIRECT_BLOCKED",
                    message=f"Zotero write endpoint returned HTTP {status} redirect (blocked).",
                )
            ],
        )

    if status >= 500:
        return ZoteroPushResult(
            ok=False,
            exit_code=ExitCode.TRANSIENT_ERROR,
            endpoint=clean_endpoint,
            skipped_blocked_count=skipped_blocked,
            status_code=status,
            warnings=warnings,
            errors=[
                CliMessage(
                    code="ZOTERO_SERVER_ERROR",
                    message=f"Zotero local API returned HTTP {status} during write.",
                )
            ],
        )

    if status < 200 or status >= 300:
        return ZoteroPushResult(
            ok=False,
            exit_code=ExitCode.ERROR,
            endpoint=clean_endpoint,
            skipped_blocked_count=skipped_blocked,
            status_code=status,
            warnings=warnings,
            errors=[
                CliMessage(
                    code="ZOTERO_PUSH_FAILED",
                    message=f"Zotero local write API returned unexpected HTTP {status}.",
                )
            ],
        )

    pushed_count = len(eligible)
    failed_count = 0
    try:
        body = json.loads(raw_body.decode("utf-8", errors="replace"))
    except (json.JSONDecodeError, ValueError):
        body = None
    if isinstance(body, dict) and ("successful" in body or "failed" in body):
        successful = body.get("successful")
        unchanged = body.get("unchanged")
        failed = body.get("failed")
        pushed_count = (
            (len(successful) if isinstance(successful, (dict, list)) else 0)
            + (len(unchanged) if isinstance(unchanged, (dict, list)) else 0)
        )
        failed_count = len(failed) if isinstance(failed, (dict, list)) else 0

    pushed_ids = [rec.source_id for rec in eligible]
    payload_sha = sha256_bytes(
        json.dumps(payload_items, ensure_ascii=False, sort_keys=True).encode("utf-8")
    )
    safe_note = redact_secrets(
        f"Pushed {pushed_count} source(s) to Zotero local API "
        f"(failed={failed_count}, skipped_blocked={skipped_blocked}).",
        extra_secrets=extra_secrets,
    )[:480]
    prov = record_event(
        ws,
        activity_type="export_artifact",
        tool_name="ri interop zotero-push",
        used_entity_ids=pushed_ids,
        output_sha256=payload_sha,
        llm_involved=False,
        disclosure_category="none",
        human_verified=True,
        summary_note=safe_note,
    )

    return ZoteroPushResult(
        ok=failed_count == 0,
        exit_code=ExitCode.OK if failed_count == 0 else ExitCode.ERROR,
        endpoint=clean_endpoint,
        pushed_count=pushed_count,
        skipped_blocked_count=skipped_blocked,
        failed_count=failed_count,
        status_code=status,
        pushed_source_ids=pushed_ids,
        warnings=warnings,
        provenance_event_id=prov.prov_id,
    )


def import_better_bibtex_csl(
    ws: Workspace,
    csl_json_path: Path | str,
    *,
    save: bool = False,
    attested_by: str = "researcher",
) -> BbtImportResult:
    """Import a Better BibTeX pull-exported CSL-JSON file offline into honest SourceRecords."""
    path = Path(csl_json_path).resolve()
    if not path.is_file():
        return BbtImportResult(
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            input_path=str(path),
            errors=[
                CliMessage(
                    code="INPUT_FILE_NOT_FOUND",
                    message=f"Better BibTeX CSL-JSON file not found: {path}",
                )
            ],
        )

    raw_text = read_text_utf8(path)
    try:
        loaded = json.loads(raw_text)
        raw_items = _extract_item_list(loaded)
    except (json.JSONDecodeError, ValueError) as exc:
        return BbtImportResult(
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            input_path=str(path),
            errors=[
                CliMessage(
                    code="INVALID_CSL_JSON",
                    message=f"Failed to parse Better BibTeX CSL-JSON file {path.name}: {exc}",
                )
            ],
        )

    records, new_count, saved_count, dup_skipped, skipped_items, warnings = _ingest_raw_items(
        ws,
        raw_items,
        origin_tag="better_bibtex_import",
        attested_by=attested_by,
        attestation_note=(
            "Imported from Better BibTeX CSL-JSON export "
            "(metadata only; pending Layer A verification)"
        ),
        save=save,
    )

    digest = sha256_file(path)
    safe_note = redact_secrets(
        f"Imported {len(raw_items)} Better BibTeX CSL-JSON item(s) from {path.name} "
        f"(new={new_count}, saved={saved_count}, duplicates_skipped={dup_skipped})."
    )[:480]
    prov = record_event(
        ws,
        activity_type="api_discovery",
        tool_name="ri interop bbt-import",
        generated_entity_ids=[r.source_id for r in records] if save else [],
        input_sha256=digest,
        llm_involved=False,
        disclosure_category="none",
        human_verified=False,
        summary_note=safe_note,
    )

    return BbtImportResult(
        ok=True,
        exit_code=ExitCode.OK,
        input_path=str(path),
        records=records,
        new_count=new_count,
        saved_count=saved_count,
        duplicates_skipped=dup_skipped,
        skipped_items=skipped_items,
        warnings=warnings,
        provenance_event_id=prov.prov_id,
    )
