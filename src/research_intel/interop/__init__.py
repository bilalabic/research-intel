"""Researcher tool interoperability: Zotero Local API, Better BibTeX, Obsidian, Pandoc."""

from __future__ import annotations

from research_intel.interop.obsidian import ObsidianExportResult, export_obsidian_vault
from research_intel.interop.pandoc import (
    PANDOC_TIMEOUT,
    SUPPORTED_CSL_STYLES,
    SUPPORTED_OUTPUT_FORMATS,
    PandocBundle,
    PandocExecutionResult,
    export_pandoc_bundle,
    normalize_pandoc_citations,
    run_pandoc_if_available,
)
from research_intel.interop.zotero import (
    DEFAULT_ZOTERO_BASE_URL,
    BbtImportResult,
    ZoteroPullResult,
    ZoteroPushResult,
    ZoteroSecurityError,
    import_better_bibtex_csl,
    pull_from_zotero,
    push_to_zotero,
    validate_zotero_url,
)

__all__ = [
    "BbtImportResult",
    "DEFAULT_ZOTERO_BASE_URL",
    "ObsidianExportResult",
    "PANDOC_TIMEOUT",
    "PandocBundle",
    "PandocExecutionResult",
    "SUPPORTED_CSL_STYLES",
    "SUPPORTED_OUTPUT_FORMATS",
    "ZoteroPullResult",
    "ZoteroPushResult",
    "ZoteroSecurityError",
    "export_obsidian_vault",
    "export_pandoc_bundle",
    "import_better_bibtex_csl",
    "normalize_pandoc_citations",
    "pull_from_zotero",
    "push_to_zotero",
    "run_pandoc_if_available",
    "validate_zotero_url",
]
