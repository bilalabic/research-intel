"""Source catalog schema (``sources/catalog.json``, CSL-JSON + verification + tiered evidence)."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, model_serializer

from research_intel.schemas.common import (
    DOI_PATTERN,
    SCHEMA_VERSION,
    EvidenceTier,
    IsoDatetime,
    Sha256Hex,
    VerificationStatus,
    utc_now_iso,
)

CslType = Literal[
    "article-journal",
    "paper-conference",
    "article",
    "book",
    "chapter",
    "thesis",
    "report",
    "dataset",
    "software",
    "legislation",
    "standard",
    "webpage",
]

AttestationReason = Literal[
    "paywalled_paper",
    "printed_book",
    "legal_or_technical_standard",
    "yok_thesis_awaiting_pdf",
    "institutional_report",
]

LifecycleStatus = Literal[
    "candidate",
    "screened_in",
    "screened_out",
    "verified",
    "full_text_parsed",
    "synthesized",
    "cited",
    "blocked_unverified",
    "blocked_retracted",
]

RetractionStatus = Literal[
    "clean",
    "retracted",
    "expression_of_concern",
    "corrected_notice",
    "unchecked",
]

VorStatus = Literal[
    "vor",
    "preprint_only",
    "superseded_by_vor",
    "not_applicable",
    "unknown",
]

AuthoritySource = Literal[
    "crossref",
    "openalex",
    "semantic_scholar",
    "europe_pmc",
    "pubmed",
    "arxiv",
    "unpaywall",
    "datacite",
    "core",
    "orcid",
    "retraction_watch_offline",
    "tr_dizin",
    "dergipark_oai",
    "harman_oai",
    "manual_hitl",
]

IngestMethod = Literal[
    "oa_api",
    "jats_xml",
    "manual_hitl_upload",
    "zotero_sync",
    "abstract_only",
    "metadata_only",
]


class CslAuthor(BaseModel):
    """CSL-JSON author name entry."""

    model_config = ConfigDict(extra="allow")

    family: str | None = None
    given: str | None = None
    literal: str | None = None

    @model_serializer(mode="wrap")
    def _omit_nones(self, handler: Any) -> dict[str, Any]:
        raw = handler(self)
        return {k: v for k, v in raw.items() if v is not None}


class CslIssued(BaseModel):
    """CSL-JSON issued date structure."""

    model_config = ConfigDict(extra="allow", populate_by_name=True)

    date_parts: list[list[int]] = Field(default_factory=list, alias="date-parts")


class CslItem(BaseModel):
    """CSL-JSON (``csl-data.json``) bibliographic item embedded in ``SourceRecord``."""

    model_config = ConfigDict(extra="allow", populate_by_name=True)

    id: str = Field(..., min_length=1)
    type: CslType
    title: str = Field(..., min_length=1)
    author: list[CslAuthor] | None = None
    issued: CslIssued | None = None
    container_title: str | None = Field(default=None, alias="container-title")
    volume: str | int | None = None
    issue: str | int | None = None
    page: str | None = None
    DOI: str | None = None
    ISBN: str | None = None
    URL: str | None = None
    language: str | None = None
    abstract: str | None = None

    @model_serializer(mode="wrap")
    def _omit_nones(self, handler: Any) -> dict[str, Any]:
        raw = handler(self)
        return {k: v for k, v in raw.items() if v is not None}


class SourceIdentifiers(BaseModel):
    """Normalized external academic identifiers for a source."""

    model_config = ConfigDict(extra="forbid")

    doi: str | None = Field(default=None, pattern=DOI_PATTERN)
    openalex_id: str | None = Field(default=None, pattern=r"^W[0-9]+$")
    s2_paper_id: str | None = None
    pmid: str | None = Field(default=None, pattern=r"^[0-9]+$")
    pmcid: str | None = Field(default=None, pattern=r"^PMC[0-9]+$")
    arxiv_id: str | None = None
    isbn: str | None = None
    trdizin_id: str | None = None
    dergipark_oai_id: str | None = None
    yok_thesis_no: str | None = Field(default=None, pattern=r"^[0-9]{4,10}$")
    zotero_item_key: str | None = None


class UserAttestation(BaseModel):
    """Explicit human attestation required for ``L3_METADATA_CITED`` sources."""

    model_config = ConfigDict(extra="forbid")

    attested_by: str = Field(..., min_length=1)
    attested_at: IsoDatetime = Field(default_factory=utc_now_iso)
    reason: AttestationReason
    notes: str | None = Field(default=None, max_length=500)


class SourceVerification(BaseModel):
    """Layer A reconciliation, retraction, and preprint-to-VoR verification state."""

    model_config = ConfigDict(extra="forbid")

    status: VerificationStatus = VerificationStatus.UNVERIFIED
    reconciliation_score: float | None = Field(default=None, ge=0.0, le=1.0)
    retraction_status: RetractionStatus = "unchecked"
    allow_retracted_as_subject: bool = False
    retraction_reason: str | None = None
    retraction_doi: str | None = None
    retraction_date: str | None = None
    retraction_source: str | None = None
    vor_status: VorStatus = "unknown"
    superseded_by_doi: str | None = None
    peer_reviewed: bool | None = None
    sources_consulted: list[AuthoritySource] = Field(default_factory=list)
    issues: list[str] = Field(default_factory=list)
    checked_at: IsoDatetime = Field(default_factory=utc_now_iso)


class SourceFiles(BaseModel):
    """Local ingested files and hashes associated with a source."""

    model_config = ConfigDict(extra="forbid")

    local_pdf_path: str | None = None
    pdf_sha256: Sha256Hex | None = None
    jats_xml_path: str | None = None
    jats_sha256: Sha256Hex | None = None
    oa_pdf_url: str | None = None
    content_license: str | None = None
    ingest_method: IngestMethod = "metadata_only"


class SourceRecord(BaseModel):
    """Single source entry inside ``sources/catalog.json``."""

    model_config = ConfigDict(extra="forbid")

    source_id: str = Field(..., pattern=r"^src-[a-z0-9_-]{4,64}$")
    citekey: str = Field(..., pattern=r"^[A-Za-z][A-Za-z0-9_:-]{2,64}$")
    csl: CslItem
    identifiers: SourceIdentifiers = Field(default_factory=SourceIdentifiers)
    evidence_tier: EvidenceTier = EvidenceTier.UNVERIFIED_BLOCKED
    user_attestation: UserAttestation | None = None
    lifecycle_status: LifecycleStatus = "candidate"
    verification: SourceVerification = Field(default_factory=SourceVerification)
    files: SourceFiles = Field(default_factory=SourceFiles)
    tags: list[str] = Field(default_factory=list)

    @property
    def retraction_status(self) -> RetractionStatus:
        return self.verification.retraction_status

    @retraction_status.setter
    def retraction_status(self, value: RetractionStatus) -> None:
        self.verification.retraction_status = value

    @property
    def vor_doi(self) -> str | None:
        return self.verification.superseded_by_doi

    @vor_doi.setter
    def vor_doi(self, value: str | None) -> None:
        self.verification.superseded_by_doi = value

    @property
    def local_pdf_path(self) -> str | None:
        return self.files.local_pdf_path

    @local_pdf_path.setter
    def local_pdf_path(self, value: str | None) -> None:
        self.files.local_pdf_path = value

    @property
    def doc_sha256(self) -> str | None:
        return self.files.pdf_sha256 or self.files.jats_sha256

    @doc_sha256.setter
    def doc_sha256(self, value: str | None) -> None:
        self.files.pdf_sha256 = value


class SourceCatalog(BaseModel):
    """Canonical ``sources/catalog.json`` container matching ``catalog.schema.json`` v2.0.0."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["2.0.0"] = SCHEMA_VERSION
    updated_at: IsoDatetime = Field(default_factory=utc_now_iso)
    sources: list[SourceRecord] = Field(default_factory=list)

    # Lazy O(1) lookup indices (excluded from serialization & schema validation).
    _by_id: dict[str, SourceRecord] = PrivateAttr(default_factory=dict)
    _pos_by_id: dict[str, int] = PrivateAttr(default_factory=dict)
    _by_citekey: dict[str, SourceRecord] = PrivateAttr(default_factory=dict)
    _by_doi: dict[str, SourceRecord] = PrivateAttr(default_factory=dict)
    _doi_index_ready: bool = PrivateAttr(default=False)
    _index_sig: tuple[int, int, int, int, int] | None = PrivateAttr(default=None)

    def _current_sig(self) -> tuple[int, int, int, int, int]:
        sources = self.sources
        n = len(sources)
        if n == 0:
            return (0, id(sources), 0, 0, 0)
        return (n, id(sources), id(sources[0]), id(sources[n // 2]), id(sources[-1]))

    def invalidate_indices(self) -> None:
        """Force lazy lookup indices to rebuild on the next query."""
        self._by_id.clear()
        self._pos_by_id.clear()
        self._by_citekey.clear()
        self._by_doi.clear()
        self._doi_index_ready = False
        self._index_sig = None

    def _rebuild_core_indices(self) -> None:
        by_id: dict[str, SourceRecord] = {}
        pos_by_id: dict[str, int] = {}
        by_citekey: dict[str, SourceRecord] = {}
        for idx, src in enumerate(self.sources):
            if src.source_id not in by_id:
                by_id[src.source_id] = src
                pos_by_id[src.source_id] = idx
            if src.citekey not in by_citekey:
                by_citekey[src.citekey] = src
        self._by_id = by_id
        self._pos_by_id = pos_by_id
        self._by_citekey = by_citekey
        self._by_doi = {}
        self._doi_index_ready = False
        self._index_sig = self._current_sig()

    def _ensure_core_indices(self) -> None:
        if self._index_sig != self._current_sig():
            self._rebuild_core_indices()

    def _ensure_doi_index(self) -> None:
        self._ensure_core_indices()
        if self._doi_index_ready:
            return
        from research_intel.schemas._primitives import normalize_doi

        by_doi: dict[str, SourceRecord] = {}
        for src in self.sources:
            norm = normalize_doi(src.identifiers.doi or src.csl.DOI)
            if norm and norm not in by_doi:
                by_doi[norm] = src
        self._by_doi = by_doi
        self._doi_index_ready = True

    def get_by_id(self, source_id: str) -> SourceRecord | None:
        self._ensure_core_indices()
        rec = self._by_id.get(source_id)
        if rec is not None:
            pos = self._pos_by_id.get(source_id)
            if (
                pos is not None
                and pos < len(self.sources)
                and self.sources[pos] is rec
                and rec.source_id == source_id
            ):
                return rec
            self._rebuild_core_indices()
            return self._by_id.get(source_id)
        return None

    def get_by_citekey(self, citekey: str) -> SourceRecord | None:
        self._ensure_core_indices()
        rec = self._by_citekey.get(citekey)
        if rec is not None:
            if rec.citekey == citekey and self._by_id.get(rec.source_id) is rec:
                return rec
            self._rebuild_core_indices()
            return self._by_citekey.get(citekey)
        return None

    def get_by_doi(self, doi: str) -> SourceRecord | None:
        from research_intel.schemas._primitives import normalize_doi

        needle = normalize_doi(doi)
        if not needle:
            return None
        self._ensure_doi_index()
        rec = self._by_doi.get(needle)
        if rec is not None:
            if normalize_doi(rec.identifiers.doi or rec.csl.DOI) == needle:
                pos = self._pos_by_id.get(rec.source_id)
                if pos is not None and pos < len(self.sources) and self.sources[pos] is rec:
                    return rec
            self._rebuild_core_indices()
            self._ensure_doi_index()
            return self._by_doi.get(needle)
        return None

    def upsert(self, record: SourceRecord) -> None:
        self._ensure_core_indices()
        existing_idx = self._pos_by_id.get(record.source_id)
        if existing_idx is not None:
            if (
                existing_idx >= len(self.sources)
                or self.sources[existing_idx].source_id != record.source_id
            ):
                self._rebuild_core_indices()
                existing_idx = self._pos_by_id.get(record.source_id)

        if existing_idx is not None:
            old = self.sources[existing_idx]
            same_obj = old is record
            self.sources[existing_idx] = record
            self._by_id[record.source_id] = record
            if (
                old.citekey != record.citekey
                or self._by_citekey.get(record.citekey) is not old
            ):
                # Covers copy-updated citekeys and in-place rec.citekey mutations
                # (when old is record, a mutated citekey cannot already map to old).
                self._rebuild_core_indices()
                self.updated_at = utc_now_iso()
                return
            if not same_obj:
                self._by_citekey[record.citekey] = record
            if self._doi_index_ready:
                if same_obj:
                    self._doi_index_ready = False
                    self._by_doi.clear()
                else:
                    from research_intel.schemas._primitives import normalize_doi

                    old_doi = normalize_doi(old.identifiers.doi or old.csl.DOI)
                    new_doi = normalize_doi(record.identifiers.doi or record.csl.DOI)
                    if (
                        old_doi != new_doi
                        or (new_doi and self._by_doi.get(new_doi) is not old)
                    ):
                        self._doi_index_ready = False
                        self._by_doi.clear()
                    elif old_doi:
                        self._by_doi[old_doi] = record
            self._index_sig = self._current_sig()
            self.updated_at = utc_now_iso()
            return

        new_idx = len(self.sources)
        self.sources.append(record)
        self._pos_by_id[record.source_id] = new_idx
        self._by_id[record.source_id] = record
        self._by_citekey.setdefault(record.citekey, record)
        if self._doi_index_ready:
            from research_intel.schemas._primitives import normalize_doi

            norm_doi = normalize_doi(record.identifiers.doi or record.csl.DOI)
            if norm_doi:
                self._by_doi.setdefault(norm_doi, record)
        self._index_sig = self._current_sig()
        self.updated_at = utc_now_iso()
