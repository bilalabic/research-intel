"""Evidence unit and document anchor span schemas (``knowledge/evidence.jsonl``, v2.0.0)."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from research_intel.schemas.common import (
    SCHEMA_VERSION,
    IsoDatetime,
    Sha256Hex,
    VerifiedEvidenceTier,
    utc_now_iso,
)

ParserEngine = Literal[
    "jats_xml",
    "pypdfium2",
    "pdfplumber",
    "docling",
    "grobid",
    "api_abstract",
    "metadata_attestation",
    "legacy_import",
]

AnchorStatus = Literal[
    "exact_match",
    "normalized_match",
    "abstract_matched",
    "metadata_attested",
    "legacy_unanchored",
    "mismatch",
]

EvidenceKind = Literal[
    "quote",
    "finding",
    "table_cell",
    "metric",
    "method_detail",
    "sample_info",
    "limitation",
    "conflict_of_interest",
    "abstract_summary",
    "metadata_attestation",
]

DataOrigin = Literal["literature_extracted", "real_measured", "synthetic_demo"]

_VERIFIED_ANCHOR_STATUSES: frozenset[str] = frozenset(
    {"exact_match", "normalized_match", "abstract_matched", "metadata_attested"}
)


class SourceSpan(BaseModel):
    """Deterministic anchor pointing to a passage/cell in a parsed document or abstract."""

    model_config = ConfigDict(extra="forbid")

    parser_engine: ParserEngine
    doc_sha256: Sha256Hex | None = None
    page_no: int | None = Field(default=None, ge=1)
    bbox: tuple[float, float, float, float] | None = None
    char_start: int | None = Field(default=None, ge=0)
    char_end: int | None = Field(default=None, ge=0)
    section_path: str | None = None
    xpath: str | None = None
    anchor_status: AnchorStatus

    @model_validator(mode="before")
    @classmethod
    def _unpack_charspan(cls, data: Any) -> Any:
        if isinstance(data, dict) and "charspan" in data:
            copied = dict(data)
            span = copied.pop("charspan")
            if span is not None:
                if not isinstance(span, (list, tuple)) or len(span) != 2:
                    raise ValueError("charspan must be a 2-tuple of (char_start, char_end)")
                copied.setdefault("char_start", span[0])
                copied.setdefault("char_end", span[1])
            return copied
        return data

    @model_validator(mode="after")
    def _check_char_bounds(self) -> SourceSpan:
        if (
            self.char_start is not None
            and self.char_end is not None
            and self.char_end < self.char_start
        ):
            raise ValueError("char_end must be >= char_start")
        return self

    @property
    def charspan(self) -> tuple[int, int] | None:
        if self.char_start is not None and self.char_end is not None:
            return (self.char_start, self.char_end)
        return None

    @property
    def anchor_verified(self) -> bool:
        return self.anchor_status in _VERIFIED_ANCHOR_STATUSES


class EvidenceUnit(BaseModel):
    """Single evidence line in ``knowledge/evidence.jsonl`` matching ``evidence.schema.json``."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["2.0.0"] = SCHEMA_VERSION
    evidence_id: str = Field(..., pattern=r"^ev-[a-z0-9_-]{6,64}$")
    source_id: str = Field(..., pattern=r"^src-[a-z0-9_-]{4,64}$")
    evidence_tier: VerifiedEvidenceTier
    kind: EvidenceKind
    verbatim_quote: str = Field(..., min_length=1, max_length=4000)
    surrounding_context: str | None = Field(default=None, max_length=6000)
    structured_values: dict[str, str | int | float | bool | None] = Field(default_factory=dict)
    anchor: SourceSpan
    anchor_verified: bool
    data_origin: DataOrigin = "literature_extracted"
    created_at: IsoDatetime = Field(default_factory=utc_now_iso)

    @model_validator(mode="after")
    def _check_anchor_consistency(self) -> EvidenceUnit:
        if self.anchor_verified and self.anchor.anchor_status == "mismatch":
            raise ValueError(
                "anchor_verified cannot be True when anchor.anchor_status is 'mismatch'"
            )
        return self
