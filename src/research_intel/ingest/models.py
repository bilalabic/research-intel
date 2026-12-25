"""Canonical parsed document models for MIT-clean document ingestion (v2.0)."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from research_intel.schemas.common import Sha256Hex
from research_intel.schemas.evidence import ParserEngine


class ExtractedTable(BaseModel):
    """Structured table extracted from a JATS XML or PDF document."""

    model_config = ConfigDict(extra="forbid")

    page_no: int | None = Field(default=None, ge=1)
    table_index: int = Field(default=0, ge=0)
    headers: list[str] = Field(default_factory=list)
    rows: list[list[str]] = Field(default_factory=list)
    caption: str | None = None
    xpath: str | None = None
    bbox: tuple[float, float, float, float] | None = None
    strategy: str | None = None


class DocumentPage(BaseModel):
    """Single page of an ingested document with character offsets into ``full_text``."""

    model_config = ConfigDict(extra="forbid")

    page_no: int = Field(..., ge=1)
    text: str = ""
    char_count: int = Field(default=0, ge=0)
    char_start: int = Field(default=0, ge=0)
    char_end: int = Field(default=0, ge=0)
    width_pt: float | None = None
    height_pt: float | None = None
    tables: list[ExtractedTable] = Field(default_factory=list)
    captions: list[dict[str, Any]] = Field(default_factory=list)
    footnotes: list[str] = Field(default_factory=list)


class DocumentSection(BaseModel):
    """Hierarchical section extracted from JATS XML or structured PDF/draft."""

    model_config = ConfigDict(extra="forbid")

    section_id: str | None = None
    title: str = Field(..., min_length=1)
    level: int = Field(default=1, ge=1, le=6)
    text: str = ""
    xpath: str | None = None
    page_no: int | None = Field(default=None, ge=1)
    char_start: int | None = Field(default=None, ge=0)
    char_end: int | None = Field(default=None, ge=0)


class CanonicalDocument(BaseModel):
    """Canonical representation of an ingested academic document (Tier 0 JATS / Tier 1 PDF)."""

    model_config = ConfigDict(extra="forbid")

    doc_id: str = Field(..., min_length=1)
    source_id: str | None = None
    doc_sha256: Sha256Hex
    parser_backend: ParserEngine
    page_count: int = Field(..., ge=0)
    pages: list[DocumentPage] = Field(default_factory=list)
    sections: list[DocumentSection] = Field(default_factory=list)
    full_text: str = ""
    low_text_density_warning: bool = False
    title: str | None = None
    abstract: str | None = None
    tables: list[ExtractedTable] = Field(default_factory=list)
    captions: list[dict[str, Any]] = Field(default_factory=list)
    footnotes: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)
