"""MIT-clean document ingestion package (Tier 0 JATS XML, Tier 1 PDF, generalized draft import)."""

from __future__ import annotations

from research_intel.ingest.draft import (
    DraftHeading,
    DraftImportResult,
    convert_draft_to_markdown,
    extract_markdown_headings,
    import_draft,
    summarize_draft,
)
from research_intel.ingest.jats import parse_jats, parse_jats_bytes, parse_jats_file
from research_intel.ingest.models import (
    CanonicalDocument,
    DocumentPage,
    DocumentSection,
    ExtractedTable,
)
from research_intel.ingest.pdf_light import (
    LOW_TEXT_DENSITY_CHARS_PER_PAGE,
    anchor_quote,
    parse_pdf,
)

__all__ = [
    "LOW_TEXT_DENSITY_CHARS_PER_PAGE",
    "CanonicalDocument",
    "DocumentPage",
    "DocumentSection",
    "DraftHeading",
    "DraftImportResult",
    "ExtractedTable",
    "anchor_quote",
    "convert_draft_to_markdown",
    "extract_markdown_headings",
    "import_draft",
    "parse_jats",
    "parse_jats_bytes",
    "parse_jats_file",
    "parse_pdf",
    "summarize_draft",
]
