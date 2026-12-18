"""Academic exporters, OOXML builder, PDF rendering/checks, statistics, and Okabe-Ito plotting.

Uses PEP 562 lazy attribute loading so importing ``research_intel.export`` (or lightweight
submodules like ``bib_csl``) never eagerly loads ``matplotlib``, ``scipy``, ``numpy``,
``python-docx``, ``openpyxl``, ``pypdf``, or ``pypdfium2``.
"""

from __future__ import annotations

import importlib
from typing import Any

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    # bib_csl
    "CitationStyle": ("research_intel.export.bib_csl", "CitationStyle"),
    "check_citations": ("research_intel.export.bib_csl", "check_citations"),
    "export_bibtex": ("research_intel.export.bib_csl", "export_bibtex"),
    "export_csl_json": ("research_intel.export.bib_csl", "export_csl_json"),
    "format_citations": ("research_intel.export.bib_csl", "format_citations"),
    "format_entry_apa": ("research_intel.export.bib_csl", "format_entry_apa"),
    "format_entry_tubitak": ("research_intel.export.bib_csl", "format_entry_tubitak"),
    "is_source_blocked": ("research_intel.export.bib_csl", "is_source_blocked"),
    "match_cited_sources": ("research_intel.export.bib_csl", "match_cited_sources"),
    "sort_key": ("research_intel.export.bib_csl", "sort_key"),
    "to_bibtex_entry": ("research_intel.export.bib_csl", "to_bibtex_entry"),
    # docx_writer
    "FONT": ("research_intel.export.docx_writer", "FONT"),
    "STYLE_BODY": ("research_intel.export.docx_writer", "STYLE_BODY"),
    "STYLE_CAPTION": ("research_intel.export.docx_writer", "STYLE_CAPTION"),
    "STYLE_NOTE": ("research_intel.export.docx_writer", "STYLE_NOTE"),
    "STYLE_REFERENCE": ("research_intel.export.docx_writer", "STYLE_REFERENCE"),
    "TEXT_WIDTH_CM": ("research_intel.export.docx_writer", "TEXT_WIDTH_CM"),
    "SectionWriter": ("research_intel.export.docx_writer", "SectionWriter"),
    "ensure_styles": ("research_intel.export.docx_writer", "ensure_styles"),
    "fill_cover": ("research_intel.export.docx_writer", "fill_cover"),
    "fill_date": ("research_intel.export.docx_writer", "fill_date"),
    "fill_general_info": ("research_intel.export.docx_writer", "fill_general_info"),
    "is_label": ("research_intel.export.docx_writer", "is_label"),
    "open_template": ("research_intel.export.docx_writer", "open_template"),
    "section_anchor": ("research_intel.export.docx_writer", "section_anchor"),
    "signature_table": ("research_intel.export.docx_writer", "signature_table"),
    "tr_upper": ("research_intel.export.docx_writer", "tr_upper"),
    # figstyle
    "DEFAULT_SYNTHETIC_WATERMARK": (
        "research_intel.export.figstyle",
        "DEFAULT_SYNTHETIC_WATERMARK",
    ),
    "PALETTE": ("research_intel.export.figstyle", "PALETTE"),
    "STYLE": ("research_intel.export.figstyle", "STYLE"),
    "TEXT_WIDTH_IN": ("research_intel.export.figstyle", "TEXT_WIDTH_IN"),
    "add_synthetic_watermark": ("research_intel.export.figstyle", "add_synthetic_watermark"),
    "apply_figstyle": ("research_intel.export.figstyle", "apply"),
    "save_figure": ("research_intel.export.figstyle", "save"),
    "turkish_decimal": ("research_intel.export.figstyle", "turkish_decimal"),
    # md_to_docx
    "build_docx": ("research_intel.export.md_to_docx", "build_docx"),
    "parse_frontmatter": ("research_intel.export.md_to_docx", "parse_frontmatter"),
    "setup_document": ("research_intel.export.md_to_docx", "setup_document"),
    # pdf_check
    "check_pdf": ("research_intel.export.pdf_check", "check_pdf"),
    "inspect_pdf_fonts": ("research_intel.export.pdf_check", "inspect_pdf_fonts"),
    # pdf_render
    "SOFFICE_TIMEOUT": ("research_intel.export.pdf_render", "SOFFICE_TIMEOUT"),
    "WORD_TIMEOUT": ("research_intel.export.pdf_render", "WORD_TIMEOUT"),
    "PdfRenderResult": ("research_intel.export.pdf_render", "PdfRenderResult"),
    "render_docx_to_pdf": ("research_intel.export.pdf_render", "render_docx_to_pdf"),
    "word_script_path": ("research_intel.export.pdf_render", "word_script_path"),
    # stats
    "Proportion": ("research_intel.export.stats", "Proportion"),
    "association_test": ("research_intel.export.stats", "association_test"),
    "cohen_kappa": ("research_intel.export.stats", "cohen_kappa"),
    "holm": ("research_intel.export.stats", "holm"),
    "mcnemar_test": ("research_intel.export.stats", "mcnemar_test"),
    "prf1": ("research_intel.export.stats", "prf1"),
    "wilson_ci": ("research_intel.export.stats", "wilson_ci"),
    "worst_case_margin": ("research_intel.export.stats", "worst_case_margin"),
    # xlsx_matrix
    "export_matrix_xlsx": ("research_intel.export.xlsx_matrix", "export_matrix_xlsx"),
    "export_workspace_matrix_xlsx": (
        "research_intel.export.xlsx_matrix",
        "export_workspace_matrix_xlsx",
    ),
    # Wave B pluggable lazy mappings (CONTRACT-06: zero Wave B edits to export/__init__.py)
    "pabak": ("research_intel.export.stats_agreement", "pabak"),
    "gwet_ac1": ("research_intel.export.stats_agreement", "gwet_ac1"),
    "export_prisma_flow": ("research_intel.export.prisma_flow", "export_prisma_flow"),
}

__all__ = sorted(_LAZY_EXPORTS)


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
