"""MIT-clean document ingestion package (Tier 0 JATS XML, Tier 1 PDF, generalized draft import).

Uses PEP 562 lazy attribute loading so importing ``research_intel.ingest`` (or lightweight
``ingest.models``) never eagerly loads ``pypdfium2``, ``pdfplumber``, ``lxml``, or ``python-docx``.
Static ``TYPE_CHECKING`` re-exports preserve precise types under ``mypy --strict``.
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from research_intel.ingest.draft import (
        DraftHeading as DraftHeading,
    )
    from research_intel.ingest.draft import (
        DraftImportResult as DraftImportResult,
    )
    from research_intel.ingest.draft import (
        convert_draft_to_markdown as convert_draft_to_markdown,
    )
    from research_intel.ingest.draft import (
        extract_markdown_headings as extract_markdown_headings,
    )
    from research_intel.ingest.draft import (
        import_draft as import_draft,
    )
    from research_intel.ingest.draft import (
        summarize_draft as summarize_draft,
    )
    from research_intel.ingest.jats import (
        parse_jats as parse_jats,
    )
    from research_intel.ingest.jats import (
        parse_jats_bytes as parse_jats_bytes,
    )
    from research_intel.ingest.jats import (
        parse_jats_file as parse_jats_file,
    )
    from research_intel.ingest.models import (
        CanonicalDocument as CanonicalDocument,
    )
    from research_intel.ingest.models import (
        DocumentPage as DocumentPage,
    )
    from research_intel.ingest.models import (
        DocumentSection as DocumentSection,
    )
    from research_intel.ingest.models import (
        ExtractedTable as ExtractedTable,
    )
    from research_intel.ingest.pdf_light import (
        LOW_TEXT_DENSITY_CHARS_PER_PAGE as LOW_TEXT_DENSITY_CHARS_PER_PAGE,
    )
    from research_intel.ingest.pdf_light import (
        anchor_quote as anchor_quote,
    )
    from research_intel.ingest.pdf_light import (
        parse_pdf as parse_pdf,
    )

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    # draft
    "DraftHeading": ("research_intel.ingest.draft", "DraftHeading"),
    "DraftImportResult": ("research_intel.ingest.draft", "DraftImportResult"),
    "convert_draft_to_markdown": ("research_intel.ingest.draft", "convert_draft_to_markdown"),
    "extract_markdown_headings": ("research_intel.ingest.draft", "extract_markdown_headings"),
    "import_draft": ("research_intel.ingest.draft", "import_draft"),
    "summarize_draft": ("research_intel.ingest.draft", "summarize_draft"),
    # jats
    "parse_jats": ("research_intel.ingest.jats", "parse_jats"),
    "parse_jats_bytes": ("research_intel.ingest.jats", "parse_jats_bytes"),
    "parse_jats_file": ("research_intel.ingest.jats", "parse_jats_file"),
    # models
    "CanonicalDocument": ("research_intel.ingest.models", "CanonicalDocument"),
    "DocumentPage": ("research_intel.ingest.models", "DocumentPage"),
    "DocumentSection": ("research_intel.ingest.models", "DocumentSection"),
    "ExtractedTable": ("research_intel.ingest.models", "ExtractedTable"),
    # pdf_light
    "LOW_TEXT_DENSITY_CHARS_PER_PAGE": (
        "research_intel.ingest.pdf_light",
        "LOW_TEXT_DENSITY_CHARS_PER_PAGE",
    ),
    "anchor_quote": ("research_intel.ingest.pdf_light", "anchor_quote"),
    "parse_pdf": ("research_intel.ingest.pdf_light", "parse_pdf"),
}

__all__ = sorted(_LAZY_EXPORTS)

if not TYPE_CHECKING:

    def __getattr__(name: str) -> Any:
        target = _LAZY_EXPORTS.get(name)
        if target is None:
            raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
        module_name, attr_name = target
        module = importlib.import_module(module_name)
        value = getattr(module, attr_name)
        globals()[name] = value
        return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
