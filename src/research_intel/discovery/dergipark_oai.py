"""DergiPark targeted OAI-PMH v2.0 harvester and manual BibTeX/RIS export importer.

Implements v2.0 ethical discovery policy (ADR-010, ADR-012):
- **STRICTLY ZERO HTML SCRAPING:** Only speaks standards-compliant OAI-PMH v2.0 XML
  (``verb=ListRecords&metadataPrefix=oai_dc``) and fails closed if an endpoint returns HTML.
- XXE-safe ``lxml.etree`` parsing (``resolve_entities=False``, ``no_network=True``,
  ``load_dtd=False``, ``dtd_validation=False``, ``huge_tree=False``).
- Polite ``1.0–3.0s`` pacing with single-concurrency lock and ``resumptionToken`` pagination
  strictly bounded by ``max_pages``.
- Canonical keyless disk caching under ``.research/cache/``.
- Converts Dublin Core (``dc:title``, ``dc:creator``, ``dc:date``, ``dc:identifier``,
  ``dc:description``) into CSL-JSON ``SourceRecord`` objects (``L2_ABSTRACT_ONLY`` when
  abstract is present, else ``L3_METADATA_CITED``).
- Single-article BibTeX / RIS manual export importer helper for DergiPark downloads.
"""

from __future__ import annotations

import json
import re
import threading
import time
import urllib.parse
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from lxml import etree

from research_intel.core.io_utils import read_text_utf8, sha256_bytes
from research_intel.core.provenance import record_event
from research_intel.core.security import redact_secrets, validate_public_http_url
from research_intel.core.text import fold_tr
from research_intel.core.workspace import Workspace
from research_intel.discovery.http_client import (
    AcademicHttpClient,
    clean_doi_for_schema,
    make_citekey,
    make_source_id,
    split_author_name,
)
from research_intel.discovery.orchestrator import _parse_bibtex, _parse_ris
from research_intel.schemas.catalog import (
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
from research_intel.schemas.common import (
    CliMessage,
    EvidenceTier,
    ExitCode,
    VerificationStatus,
)

OAI_NS = "http://www.openarchives.org/OAI/2.0/"
OAI_DC_NS = "http://www.openarchives.org/OAI/2.0/oai_dc/"
DC_NS = "http://purl.org/dc/elements/1.1/"

OAI_MIN_PACE_SEC = 1.0
OAI_MAX_PACE_SEC = 3.0
OAI_DEFAULT_PACE_SEC = 1.5

_YEAR_RE = re.compile(r"\b(1[89][0-9]{2}|20[0-9]{2})\b")
_DOI_EMBED_RE = re.compile(r"(10\.[0-9]{4,9}/[^\s<>\"'\]\)]+)", re.IGNORECASE)
_ISO_DATE_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}(?:T[0-9]{2}:[0-9]{2}:[0-9]{2}Z)?$")
_HTML_SNIFF_RE = re.compile(r"^\s*(?:<!doctype\s+html\b|<html\b)", re.IGNORECASE)

_DC_TYPE_MAP: dict[str, CslType] = {
    "article": "article-journal",
    "journal article": "article-journal",
    "info:eu-repo/semantics/article": "article-journal",
    "research article": "article-journal",
    "arastirma makalesi": "article-journal",
    "makale": "article-journal",
    "review": "article-journal",
    "conference": "paper-conference",
    "conferenceobject": "paper-conference",
    "proceedings": "paper-conference",
    "bildiri": "paper-conference",
    "book": "book",
    "kitap": "book",
    "bookpart": "chapter",
    "chapter": "chapter",
    "thesis": "thesis",
    "masterthesis": "thesis",
    "doctoralthesis": "thesis",
    "bachelorthesis": "thesis",
    "dissertation": "thesis",
    "tez": "thesis",
    "yuksek lisans": "thesis",
    "doktora": "thesis",
    "report": "report",
    "rapor": "report",
    "dataset": "dataset",
    "software": "software",
}

_LANG_MAP: dict[str, str] = {
    "tur": "tr",
    "tr": "tr",
    "tr-tr": "tr",
    "turkish": "tr",
    "turkce": "tr",
    "eng": "en",
    "en": "en",
    "en-us": "en",
    "en-gb": "en",
    "english": "en",
    "deu": "de",
    "ger": "de",
    "fra": "fr",
    "fre": "fr",
}


class OaiPacer:
    """Thread-safe polite OAI-PMH pacer enforcing ``1.0s <= min_interval_sec <= 3.0s``."""

    def __init__(
        self,
        min_interval_sec: float = OAI_DEFAULT_PACE_SEC,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], None] | None = None,
    ) -> None:
        if not (OAI_MIN_PACE_SEC <= min_interval_sec <= OAI_MAX_PACE_SEC):
            raise ValueError(
                f"OAI-PMH pacing interval must be between {OAI_MIN_PACE_SEC}s and "
                f"{OAI_MAX_PACE_SEC}s (ADR-010); got {min_interval_sec!r}."
            )
        self.min_interval_sec = float(min_interval_sec)
        self._clock = clock
        self._sleep_fn = sleep_fn
        self._lock = threading.Lock()
        self._last_request_at: float | None = None
        self.total_slept_sec: float = 0.0

    def wait_if_needed(self, *, sleep_fn: Callable[[float], None] | None = None) -> float:
        with self._lock:
            return self._wait_unlocked(sleep_fn=sleep_fn)

    def _wait_unlocked(self, *, sleep_fn: Callable[[float], None] | None = None) -> float:
        now = self._clock()
        slept = 0.0
        if self._last_request_at is not None:
            elapsed = now - self._last_request_at
            remaining = self.min_interval_sec - elapsed
            if remaining > 0:
                (sleep_fn or self._sleep_fn or time.sleep)(remaining)
                slept = remaining
                self.total_slept_sec += slept
                now = self._clock()
        self._last_request_at = now
        return slept

    @contextmanager
    def request_slot(
        self,
        *,
        sleep_fn: Callable[[float], None] | None = None,
    ) -> Generator[float, None, None]:
        with self._lock:
            slept = self._wait_unlocked(sleep_fn=sleep_fn)
            yield slept


_OAI_HOST_PACERS_LOCK = threading.Lock()
_OAI_HOST_PACERS: dict[str, OaiPacer] = {}


def _get_default_oai_pacer(base_url: str) -> OaiPacer:
    """Return a process-scoped thread-safe ``OaiPacer`` keyed by OAI-PMH host."""
    host = (urllib.parse.urlsplit(base_url).hostname or base_url).strip().lower()
    with _OAI_HOST_PACERS_LOCK:
        pacer = _OAI_HOST_PACERS.get(host)
        if pacer is None:
            pacer = OaiPacer()
            _OAI_HOST_PACERS[host] = pacer
        return pacer


@dataclass
class OaiHarvestResult:
    """Structured result of an OAI-PMH v2.0 ``ListRecords`` harvest."""

    base_url: str
    authority: AuthoritySource
    records: list[SourceRecord] = field(default_factory=list)
    pages_fetched: int = 0
    cache_hits: int = 0
    deleted_skipped: int = 0
    truncated: bool = False
    next_resumption_token: str | None = None
    saved_count: int = 0
    ok: bool = True
    exit_code: ExitCode = ExitCode.OK
    warnings: list[CliMessage] = field(default_factory=list)
    errors: list[CliMessage] = field(default_factory=list)
    telemetry: dict[str, Any] = field(default_factory=dict)
    provenance_event_id: str | None = None


@dataclass
class DergiParkImportResult:
    """Structured result of manual DergiPark BibTeX / RIS export import."""

    detected_format: str
    records: list[SourceRecord] = field(default_factory=list)
    saved_count: int = 0
    warnings: list[CliMessage] = field(default_factory=list)
    provenance_event_id: str | None = None


def validate_oai_base_url(url: str) -> str:
    """Validate that ``url`` is a public HTTPS OAI-PMH base URL (anti-SSRF, no creds)."""
    cleaned = url.strip()
    if not cleaned:
        raise ValueError("OAI-PMH base URL must not be empty.")
    parts = urllib.parse.urlsplit(cleaned)
    if parts.scheme.lower() != "https":
        raise ValueError(
            f"OAI-PMH base URL must use HTTPS (got scheme {parts.scheme!r}): {cleaned}"
        )
    if not parts.hostname:
        raise ValueError(f"OAI-PMH base URL is missing a valid hostname: {cleaned}")
    validate_public_http_url(cleaned, allowed_schemes=("https",), check_dns=False)
    # Strip query/fragment from base URL so verb/metadataPrefix are always controlled cleanly
    return urllib.parse.urlunsplit((parts.scheme.lower(), parts.netloc, parts.path, "", ""))


def _validate_oai_date(raw: str | None, label: str) -> str | None:
    if raw is None:
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    if not _ISO_DATE_RE.match(cleaned):
        raise ValueError(
            f"OAI-PMH {label} must use YYYY-MM-DD (or YYYY-MM-DDThh:mm:ssZ); got {raw!r}."
        )
    return cleaned


def _collapse_ws(text: str | None) -> str:
    if not text:
        return ""
    return re.sub(r"\s+", " ", text).strip()


def _local_name(tag: Any) -> str:
    if not isinstance(tag, str):
        return ""
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _make_safe_xml_parser() -> etree.XMLParser:
    """Return an XXE-hardened ``lxml.etree.XMLParser`` (zero entity expansion / network)."""
    return etree.XMLParser(
        resolve_entities=False,
        no_network=True,
        load_dtd=False,
        dtd_validation=False,
        huge_tree=False,
        remove_comments=True,
    )


def _normalize_language(raw: str | None) -> str | None:
    key = fold_tr(_collapse_ws(raw), ascii_fold=True)
    if not key:
        return None
    return _LANG_MAP.get(key, key[:8])


def _map_dc_type(types: list[str]) -> CslType:
    for raw in types:
        key = fold_tr(raw, ascii_fold=True)
        if not key:
            continue
        if key in _DC_TYPE_MAP:
            return _DC_TYPE_MAP[key]
        for token, mapped in _DC_TYPE_MAP.items():
            if token in key:
                return mapped
    return "article-journal"


def _extract_doi_and_url(identifiers: list[str]) -> tuple[str | None, str | None]:
    doi: str | None = None
    url: str | None = None
    for raw in identifiers:
        val = _collapse_ws(raw)
        if not val:
            continue
        if doi is None:
            direct = clean_doi_for_schema(val)
            if direct:
                doi = direct
            else:
                m = _DOI_EMBED_RE.search(val)
                if m:
                    candidate = clean_doi_for_schema(m.group(1))
                    if candidate:
                        doi = candidate
        if url is None and val.lower().startswith(("http://", "https://")):
            url = val
    if url is None and doi:
        url = f"https://doi.org/{doi}"
    return doi, url


def _extract_year(dates: list[str]) -> int | None:
    for raw in dates:
        m = _YEAR_RE.search(raw)
        if m:
            year = int(m.group(1))
            if 1800 <= year <= 2100:
                return year
    return None


def parse_oai_pmh_page(
    xml_text: str,
    *,
    authority: AuthoritySource = "dergipark_oai",
    existing_citekeys: set[str] | None = None,
    extra_tags: list[str] | None = None,
) -> tuple[list[SourceRecord], str | None, int, tuple[str, str] | None]:
    """Parse one OAI-PMH v2.0 ``ListRecords`` XML page using XXE-safe ``lxml``.

    Returns:
        ``(records, resumption_token, deleted_skipped, oai_error)``
        where ``oai_error`` is ``(code, message)`` if the server returned an OAI ``<error>``.

    Raises:
        ValueError: if the payload is HTML (zero HTML scraping policy) or malformed XML.
    """
    if not xml_text or not xml_text.strip():
        raise ValueError("OAI-PMH response body is empty.")
    if _HTML_SNIFF_RE.match(xml_text):
        raise ValueError(
            "Received HTML instead of OAI-PMH XML; HTML scraping is strictly forbidden (ADR-010)."
        )

    parser = _make_safe_xml_parser()
    try:
        root = etree.fromstring(xml_text.encode("utf-8"), parser=parser)
    except etree.XMLSyntaxError as exc:
        raise ValueError(f"Malformed OAI-PMH XML: {exc}") from exc

    if _local_name(root.tag).lower() == "html":
        raise ValueError(
            "Received <html> document instead of <OAI-PMH>; HTML scraping is strictly forbidden."
        )
    if _local_name(root.tag) != "OAI-PMH":
        raise ValueError(
            f"Unexpected XML root element <{_local_name(root.tag)}>; expected <OAI-PMH>."
        )

    # Check for OAI-PMH protocol <error code="..."> element
    for child in root:
        if _local_name(child.tag) == "error":
            err_code = str(child.attrib.get("code") or "oai_error").strip()
            err_msg = _collapse_ws("".join(child.itertext())) or err_code
            return [], None, 0, (err_code, err_msg)

    list_records: etree._Element | None = None
    for child in root:
        if _local_name(child.tag) == "ListRecords":
            list_records = child
            break
    if list_records is None:
        return [], None, 0, None

    records: list[SourceRecord] = []
    deleted_skipped = 0
    resumption_token: str | None = None
    citekeys = existing_citekeys if existing_citekeys is not None else set()

    for elem in list_records:
        lname = _local_name(elem.tag)
        if lname == "resumptionToken":
            tok = _collapse_ws("".join(elem.itertext()))
            resumption_token = tok or None
            continue
        if lname != "record":
            continue

        header: etree._Element | None = None
        metadata: etree._Element | None = None
        for part in elem:
            part_name = _local_name(part.tag)
            if part_name == "header":
                header = part
            elif part_name == "metadata":
                metadata = part

        if header is not None and str(header.attrib.get("status") or "").lower() == "deleted":
            deleted_skipped += 1
            continue

        oai_identifier: str | None = None
        header_datestamp: str | None = None
        if header is not None:
            for h_child in header:
                h_name = _local_name(h_child.tag)
                if h_name == "identifier" and oai_identifier is None:
                    oai_identifier = _collapse_ws("".join(h_child.itertext())) or None
                elif h_name == "datestamp" and header_datestamp is None:
                    header_datestamp = _collapse_ws("".join(h_child.itertext())) or None

        if metadata is None:
            continue

        dc_fields: dict[str, list[str]] = {
            "title": [],
            "creator": [],
            "date": [],
            "identifier": [],
            "description": [],
            "source": [],
            "publisher": [],
            "language": [],
            "type": [],
            "rights": [],
        }
        for node in metadata.iter():
            field_name = _local_name(node.tag).lower()
            if field_name in dc_fields:
                # Use direct text/itertext cleanly; XXE entities are never expanded.
                txt = _collapse_ws("".join(node.itertext()))
                if txt:
                    dc_fields[field_name].append(txt)

        if not dc_fields["title"]:
            continue

        title = dc_fields["title"][0]
        authors: list[CslAuthor] = [split_author_name(c) for c in dc_fields["creator"]]
        dates = list(dc_fields["date"])
        if header_datestamp:
            dates.append(header_datestamp)
        year = _extract_year(dates)
        doi, url = _extract_doi_and_url(dc_fields["identifier"])
        abstract = max(dc_fields["description"], key=len) if dc_fields["description"] else None
        venue = (
            dc_fields["source"][0]
            if dc_fields["source"]
            else (dc_fields["publisher"][0] if dc_fields["publisher"] else None)
        )
        language = _normalize_language(dc_fields["language"][0]) if dc_fields["language"] else None
        csl_type = _map_dc_type(dc_fields["type"])
        rights = dc_fields["rights"][0] if dc_fields["rights"] else None

        first_author = (
            (authors[0].family or authors[0].literal or authors[0].given) if authors else None
        )
        explicit_id = None
        if not doi and oai_identifier:
            prefix = "dp" if authority == "dergipark_oai" else "oai"
            explicit_id = f"{prefix}-{oai_identifier}"

        source_id = make_source_id(
            doi=doi,
            title=title,
            year=year,
            first_author=first_author,
            explicit_id=explicit_id,
        )
        citekey = make_citekey(authors, year, title, existing=citekeys)

        evidence_tier = (
            EvidenceTier.L2_ABSTRACT_ONLY if abstract else EvidenceTier.L3_METADATA_CITED
        )
        is_journal = csl_type in ("article-journal", "paper-conference")

        tags: list[str] = [authority, "oai_pmh"]
        for t in extra_tags or []:
            if t not in tags:
                tags.append(t)

        identifiers = SourceIdentifiers(
            doi=doi,
            dergipark_oai_id=oai_identifier if authority == "dergipark_oai" else None,
        )
        csl_kwargs: dict[str, Any] = {}
        if authority != "dergipark_oai" and oai_identifier:
            csl_kwargs["oai_identifier"] = oai_identifier

        record = SourceRecord(
            source_id=source_id,
            citekey=citekey,
            csl=CslItem(
                id=citekey,
                type=csl_type,
                title=title,
                author=authors or None,
                issued=CslIssued(date_parts=[[year]]) if year else None,
                container_title=venue,
                DOI=doi,
                URL=url,
                language=language,
                abstract=abstract,
                **csl_kwargs,
            ),
            identifiers=identifiers,
            evidence_tier=evidence_tier,
            lifecycle_status="candidate",
            verification=SourceVerification(
                status=VerificationStatus.PARTIAL,
                retraction_status="unchecked",
                vor_status="vor" if is_journal else "not_applicable",
                peer_reviewed=True if is_journal else None,
                sources_consulted=[authority],
            ),
            files=SourceFiles(
                content_license=rights,
                ingest_method="abstract_only" if abstract else "metadata_only",
            ),
            tags=tags,
        )
        records.append(record)

    return records, resumption_token, deleted_skipped, None


def _save_oai_records(ws: Workspace, records: list[SourceRecord]) -> int:
    with ws.update_catalog() as catalog:
        existing_dp_ids = {
            s.identifiers.dergipark_oai_id
            for s in catalog.sources
            if s.identifiers.dergipark_oai_id
        }
        saved = 0
        for rec in records:
            dup = (
                catalog.get_by_doi(rec.identifiers.doi)
                if rec.identifiers.doi
                else catalog.get_by_id(rec.source_id)
            )
            if dup is not None:
                continue
            if (
                rec.identifiers.dergipark_oai_id
                and rec.identifiers.dergipark_oai_id in existing_dp_ids
            ):
                continue
            catalog.upsert(rec)
            if rec.identifiers.dergipark_oai_id:
                existing_dp_ids.add(rec.identifiers.dergipark_oai_id)
            saved += 1
        return saved


def harvest_oai_pmh(
    base_url: str,
    *,
    from_date: str | None = None,
    until_date: str | None = None,
    set_spec: str | None = None,
    max_pages: int = 5,
    authority: AuthoritySource = "dergipark_oai",
    tool_name: str = "ri tr-discover dergipark-oai",
    extra_tags: list[str] | None = None,
    ws: Workspace | None = None,
    save: bool = False,
    http: AcademicHttpClient | None = None,
    pacer: OaiPacer | None = None,
    url_validator: Callable[[str], Any] | None = None,
) -> OaiHarvestResult:
    """Standards-compliant OAI-PMH v2.0 ``oai_dc`` harvester (zero HTML scraping)."""
    clean_base = validate_oai_base_url(base_url)
    hop_validator = url_validator or validate_oai_base_url
    validated_from = _validate_oai_date(from_date, "from_date")
    validated_until = _validate_oai_date(until_date, "until_date")
    if max_pages < 1:
        raise ValueError(f"max_pages must be >= 1; got {max_pages!r}.")

    cache_dir = ws.cache_dir if ws is not None else None
    own_http = http is None
    client = http or AcademicHttpClient(cache_dir=cache_dir)
    active_pacer = pacer if pacer is not None else _get_default_oai_pacer(clean_base)

    existing_citekeys: set[str] = set()
    if ws is not None:
        existing_citekeys = {s.citekey for s in ws.load_catalog().sources}

    all_records: list[SourceRecord] = []
    warnings: list[CliMessage] = []
    errors: list[CliMessage] = []
    pages_fetched = 0
    cache_hits = 0
    deleted_skipped = 0
    truncated = False
    next_token: str | None = None
    seen_tokens: set[str] = set()

    try:
        for page_idx in range(max_pages):
            if page_idx == 0:
                params: dict[str, Any] = {
                    "verb": "ListRecords",
                    "metadataPrefix": "oai_dc",
                }
                if validated_from:
                    params["from"] = validated_from
                if validated_until:
                    params["until"] = validated_until
                if set_spec and set_spec.strip():
                    params["set"] = set_spec.strip()
            else:
                # Per OAI-PMH v2.0 spec, resumptionToken is an exclusive argument.
                params = {
                    "verb": "ListRecords",
                    "resumptionToken": next_token,
                }

            composed_url = client._compose_url(clean_base, params)
            is_cached = (
                client.use_cache
                and client._read_cache(composed_url, expect_json=False) is not None
            )

            if is_cached:
                res = client.get_text(
                    clean_base,
                    params=params,
                    headers={"Accept": "application/xml, text/xml;q=0.9"},
                    provider=authority,
                    url_validator=hop_validator,
                )
            else:
                with active_pacer.request_slot(sleep_fn=client.sleep_fn):
                    res = client.get_text(
                        clean_base,
                        params=params,
                        headers={"Accept": "application/xml, text/xml;q=0.9"},
                        provider=authority,
                        url_validator=hop_validator,
                    )

            if not res.ok or not isinstance(res.payload, str):
                err_msg = redact_secrets(
                    res.error_message
                    or f"OAI-PMH request failed (HTTP {res.status_code})."
                )
                is_blocked = (
                    not res.transient_error
                    and res.status_code is None
                    and any(
                        tok in err_msg.lower()
                        for tok in ("blocked", "disallowed", "allowlist", "ssrf", "banned")
                    )
                )
                errors.append(
                    CliMessage(
                        code="OAI_REDIRECT_BLOCKED" if is_blocked else "OAI_FETCH_FAILED",
                        message=err_msg,
                    )
                )
                return OaiHarvestResult(
                    base_url=clean_base,
                    authority=authority,
                    records=all_records,
                    pages_fetched=pages_fetched,
                    cache_hits=cache_hits,
                    deleted_skipped=deleted_skipped,
                    ok=False,
                    exit_code=ExitCode.USAGE_ERROR if is_blocked else ExitCode.TRANSIENT_ERROR,
                    warnings=warnings,
                    errors=errors,
                    telemetry={
                        "provider": authority,
                        "pages_fetched": pages_fetched,
                        "cache_hits": cache_hits,
                        "min_interval_sec": active_pacer.min_interval_sec,
                    },
                )

            content_type = res.headers.get("content-type", "").lower()
            if "text/html" in content_type or "application/xhtml" in content_type:
                errors.append(
                    CliMessage(
                        code="HTML_SCRAPING_FORBIDDEN",
                        message=(
                            f"Endpoint {clean_base} returned Content-Type '{content_type}'. "
                            "HTML scraping is strictly prohibited (ADR-010)."
                        ),
                        remediation=(
                            "Provide a valid OAI-PMH v2.0 XML endpoint "
                            "(e.g. https://dergipark.org.tr/api/public/oai/<journal>)."
                        ),
                    )
                )
                return OaiHarvestResult(
                    base_url=clean_base,
                    authority=authority,
                    records=all_records,
                    pages_fetched=pages_fetched,
                    cache_hits=cache_hits,
                    deleted_skipped=deleted_skipped,
                    ok=False,
                    exit_code=ExitCode.USAGE_ERROR,
                    warnings=warnings,
                    errors=errors,
                    telemetry={"provider": authority, "pages_fetched": pages_fetched},
                )

            pages_fetched += 1
            if res.from_cache:
                cache_hits += 1

            try:
                page_records, token, deleted_count, oai_err = parse_oai_pmh_page(
                    res.payload,
                    authority=authority,
                    existing_citekeys=existing_citekeys,
                    extra_tags=extra_tags,
                )
            except ValueError as exc:
                err_text = str(exc)
                err_code = (
                    "HTML_SCRAPING_FORBIDDEN"
                    if "HTML scraping" in err_text
                    else "OAI_XML_PARSE_ERROR"
                )
                errors.append(CliMessage(code=err_code, message=err_text))
                return OaiHarvestResult(
                    base_url=clean_base,
                    authority=authority,
                    records=all_records,
                    pages_fetched=pages_fetched,
                    cache_hits=cache_hits,
                    deleted_skipped=deleted_skipped,
                    ok=False,
                    exit_code=ExitCode.USAGE_ERROR
                    if err_code == "HTML_SCRAPING_FORBIDDEN"
                    else ExitCode.TRANSIENT_ERROR,
                    warnings=warnings,
                    errors=errors,
                    telemetry={"provider": authority, "pages_fetched": pages_fetched},
                )

            if oai_err is not None:
                oai_code, oai_msg = oai_err
                if oai_code == "noRecordsMatch":
                    warnings.append(
                        CliMessage(
                            code="OAI_NO_RECORDS_MATCH",
                            message=f"OAI-PMH returned noRecordsMatch: {oai_msg}",
                        )
                    )
                    next_token = None
                    break
                errors.append(
                    CliMessage(
                        code=f"OAI_ERROR_{oai_code.upper()}",
                        message=f"OAI-PMH server error ({oai_code}): {oai_msg}",
                    )
                )
                return OaiHarvestResult(
                    base_url=clean_base,
                    authority=authority,
                    records=all_records,
                    pages_fetched=pages_fetched,
                    cache_hits=cache_hits,
                    deleted_skipped=deleted_skipped,
                    ok=False,
                    exit_code=ExitCode.TRANSIENT_ERROR,
                    warnings=warnings,
                    errors=errors,
                    telemetry={"provider": authority, "pages_fetched": pages_fetched},
                )

            all_records.extend(page_records)
            deleted_skipped += deleted_count
            next_token = token

            if not next_token:
                break
            if next_token in seen_tokens:
                warnings.append(
                    CliMessage(
                        code="OAI_DUPLICATE_RESUMPTION_TOKEN",
                        message="Stopped OAI-PMH pagination: server repeated a resumptionToken.",
                    )
                )
                break
            seen_tokens.add(next_token)

            if page_idx == max_pages - 1:
                truncated = True
                warnings.append(
                    CliMessage(
                        code="OAI_MAX_PAGES_REACHED",
                        message=(
                            f"Stopped OAI-PMH harvest after reaching max_pages={max_pages} "
                            "with an active resumptionToken."
                        ),
                    )
                )
                break

        saved_count = 0
        if save and ws is not None:
            saved_count = _save_oai_records(ws, all_records)

        prov_id: str | None = None
        if ws is not None:
            param_hash = sha256_bytes(
                json.dumps(
                    {
                        "authority": authority,
                        "base_url": clean_base,
                        "from_date": validated_from,
                        "until_date": validated_until,
                        "set_spec": set_spec,
                        "max_pages": max_pages,
                    },
                    sort_keys=True,
                ).encode("utf-8")
            )
            ev = record_event(
                ws,
                activity_type="api_discovery",
                tool_name=tool_name,
                parameters_sha256=param_hash,
                generated_entity_ids=[r.source_id for r in all_records] if save else [],
                llm_involved=False,
                disclosure_category="none",
                human_verified=False,
                summary_note=redact_secrets(
                    f"OAI-PMH harvest ({authority}) from {clean_base}: "
                    f"{len(all_records)} records across {pages_fetched} page(s) "
                    f"(saved={saved_count}, truncated={truncated})."
                )[:480],
            )
            prov_id = ev.prov_id

        return OaiHarvestResult(
            base_url=clean_base,
            authority=authority,
            records=all_records,
            pages_fetched=pages_fetched,
            cache_hits=cache_hits,
            deleted_skipped=deleted_skipped,
            truncated=truncated,
            next_resumption_token=next_token if truncated else None,
            saved_count=saved_count,
            ok=True,
            exit_code=ExitCode.OK,
            warnings=warnings,
            errors=errors,
            telemetry={
                "provider": authority,
                "pages_fetched": pages_fetched,
                "cache_hits": cache_hits,
                "deleted_skipped": deleted_skipped,
                "truncated": truncated,
                "min_interval_sec": active_pacer.min_interval_sec,
                "total_slept_sec": round(active_pacer.total_slept_sec, 4),
            },
            provenance_event_id=prov_id,
        )
    finally:
        if own_http:
            client.close()


def harvest_dergipark_oai(
    base_url: str,
    *,
    from_date: str | None = None,
    until_date: str | None = None,
    set_spec: str | None = None,
    max_pages: int = 5,
    ws: Workspace | None = None,
    save: bool = False,
    http: AcademicHttpClient | None = None,
    pacer: OaiPacer | None = None,
) -> OaiHarvestResult:
    """Harvest records from a targeted DergiPark journal OAI-PMH v2.0 endpoint."""
    return harvest_oai_pmh(
        base_url,
        from_date=from_date,
        until_date=until_date,
        set_spec=set_spec,
        max_pages=max_pages,
        authority="dergipark_oai",
        tool_name="ri tr-discover dergipark-oai",
        extra_tags=["dergipark"],
        ws=ws,
        save=save,
        http=http,
        pacer=pacer,
    )


def _extract_dergipark_id_from_url(url: str | None) -> str | None:
    if not url:
        return None
    m = re.search(r"dergipark\.org\.tr/(?:tr|en)?/?pub/([^/\s]+)/issue/(\d+)/(\d+)", url)
    if m:
        return f"oai:dergipark.org.tr:{m.group(1)}/{m.group(3)}"
    return None


def import_dergipark_export(
    *,
    input_path: Path | str | None = None,
    raw_text: str | None = None,
    fmt: str = "auto",
    ws: Workspace | None = None,
    save: bool = False,
    attested_by: str = "researcher",
    notes: str | None = None,
) -> DergiParkImportResult:
    """Import a manual single-article BibTeX or RIS export from DergiPark."""
    path_obj: Path | None = None
    if raw_text is None:
        if input_path is None:
            raise ValueError("Provide either input_path or raw_text for DergiPark export import.")
        path_obj = Path(input_path)
        if not path_obj.is_file():
            raise FileNotFoundError(f"DergiPark export file not found: {path_obj}")
        raw_text = read_text_utf8(path_obj)

    detected = fmt.strip().lower()
    if detected == "auto":
        if path_obj is not None and path_obj.suffix.lower() == ".bib":
            detected = "bibtex"
        elif path_obj is not None and path_obj.suffix.lower() == ".ris":
            detected = "ris"
        elif re.search(r"^TY\s{1,2}-", raw_text, re.MULTILINE):
            detected = "ris"
        elif "@" in raw_text and "{" in raw_text:
            detected = "bibtex"
        else:
            raise ValueError(
                "Could not detect BibTeX or RIS format in DergiPark export; "
                "pass fmt='bibtex' or fmt='ris'."
            )

    if detected == "bibtex":
        items = _parse_bibtex(raw_text)
    elif detected == "ris":
        items = _parse_ris(raw_text)
    else:
        raise ValueError(
            f"Unsupported DergiPark export format {detected!r}; use 'bibtex' or 'ris'."
        )

    existing_citekeys: set[str] = set()
    if ws is not None:
        existing_citekeys = {s.citekey for s in ws.load_catalog().sources}

    records: list[SourceRecord] = []
    warnings: list[CliMessage] = []

    for item in items:
        title = _collapse_ws(item.get("title"))
        if not title:
            warnings.append(
                CliMessage(
                    code="SKIPPED_UNTITLED_ENTRY",
                    message="Skipped DergiPark export entry with empty title.",
                )
            )
            continue

        authors: list[CslAuthor] = item.get("authors") or []
        year = item.get("year")
        doi = clean_doi_for_schema(item.get("doi"))
        url = _collapse_ws(item.get("url")) or (f"https://doi.org/{doi}" if doi else None)
        dp_oai_id = _extract_dergipark_id_from_url(url)
        abstract = _collapse_ws(item.get("abstract")) or None
        csl_type: CslType = item.get("type") or "article-journal"
        first_author = (
            (authors[0].family or authors[0].literal or authors[0].given) if authors else None
        )

        source_id = make_source_id(
            doi=doi,
            title=title,
            year=year,
            first_author=first_author,
            explicit_id=f"dp-{dp_oai_id}" if (dp_oai_id and not doi) else None,
        )
        citekey = make_citekey(authors, year, title, existing=existing_citekeys)
        evidence_tier = (
            EvidenceTier.L2_ABSTRACT_ONLY if abstract else EvidenceTier.L3_METADATA_CITED
        )
        attest = (
            UserAttestation(
                attested_by=attested_by,
                reason="paywalled_paper",
                notes=(notes or f"Manual DergiPark {detected.upper()} article export.")[:500],
            )
            if evidence_tier == EvidenceTier.L3_METADATA_CITED
            else None
        )

        rec = SourceRecord(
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
                URL=url,
                abstract=abstract,
            ),
            identifiers=SourceIdentifiers(
                doi=doi,
                isbn=item.get("isbn"),
                dergipark_oai_id=dp_oai_id,
            ),
            evidence_tier=evidence_tier,
            user_attestation=attest,
            lifecycle_status="candidate",
            verification=SourceVerification(
                status=VerificationStatus.MANUAL_HITL_VERIFIED
                if evidence_tier == EvidenceTier.L3_METADATA_CITED
                else VerificationStatus.PARTIAL,
                retraction_status="unchecked",
                vor_status="vor" if csl_type == "article-journal" else "unknown",
                peer_reviewed=True if csl_type == "article-journal" else None,
                sources_consulted=["dergipark_oai", "manual_hitl"],
            ),
            files=SourceFiles(
                ingest_method="abstract_only" if abstract else "metadata_only",
            ),
            tags=["dergipark", "manual_export", f"import_{detected}"],
        )
        records.append(rec)

    saved_count = 0
    if save and ws is not None:
        saved_count = _save_oai_records(ws, records)

    prov_id: str | None = None
    if ws is not None:
        ev = record_event(
            ws,
            activity_type="api_discovery",
            tool_name="research_intel.discovery.dergipark_oai:import_dergipark_export",
            generated_entity_ids=[r.source_id for r in records] if save else [],
            input_sha256=sha256_bytes(raw_text.encode("utf-8")),
            llm_involved=False,
            disclosure_category="none",
            human_verified=True,
            summary_note=(
                f"Imported {len(records)} manual DergiPark {detected.upper()} record(s) "
                f"(saved={saved_count})."
            ),
        )
        prov_id = ev.prov_id

    return DergiParkImportResult(
        detected_format=detected,
        records=records,
        saved_count=saved_count,
        warnings=warnings,
        provenance_event_id=prov_id,
    )
