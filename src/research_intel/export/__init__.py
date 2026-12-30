"""Academic exporters, OOXML builder, PDF rendering/checks, statistics, and Okabe-Ito plotting.

Uses PEP 562 lazy attribute loading so importing ``research_intel.export`` (or lightweight
submodules like ``bib_csl``) never eagerly loads ``matplotlib``, ``scipy``, ``numpy``,
``python-docx``, ``openpyxl``, ``pypdf``, or ``pypdfium2``. Static ``TYPE_CHECKING``
re-exports preserve precise types under ``mypy --strict``.
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from research_intel.export.bib_csl import (
        CitationStyle as CitationStyle,
    )
    from research_intel.export.bib_csl import (
        check_citations as check_citations,
    )
    from research_intel.export.bib_csl import (
        export_bibtex as export_bibtex,
    )
    from research_intel.export.bib_csl import (
        export_csl_json as export_csl_json,
    )
    from research_intel.export.bib_csl import (
        format_citations as format_citations,
    )
    from research_intel.export.bib_csl import (
        format_entry_apa as format_entry_apa,
    )
    from research_intel.export.bib_csl import (
        format_entry_tubitak as format_entry_tubitak,
    )
    from research_intel.export.bib_csl import (
        is_source_blocked as is_source_blocked,
    )
    from research_intel.export.bib_csl import (
        match_cited_sources as match_cited_sources,
    )
    from research_intel.export.bib_csl import (
        sort_key as sort_key,
    )
    from research_intel.export.bib_csl import (
        to_bibtex_entry as to_bibtex_entry,
    )
    from research_intel.export.docx_writer import (
        FONT as FONT,
    )
    from research_intel.export.docx_writer import (
        STYLE_BODY as STYLE_BODY,
    )
    from research_intel.export.docx_writer import (
        STYLE_CAPTION as STYLE_CAPTION,
    )
    from research_intel.export.docx_writer import (
        STYLE_NOTE as STYLE_NOTE,
    )
    from research_intel.export.docx_writer import (
        STYLE_REFERENCE as STYLE_REFERENCE,
    )
    from research_intel.export.docx_writer import (
        TEXT_WIDTH_CM as TEXT_WIDTH_CM,
    )
    from research_intel.export.docx_writer import (
        SectionWriter as SectionWriter,
    )
    from research_intel.export.docx_writer import (
        ensure_styles as ensure_styles,
    )
    from research_intel.export.docx_writer import (
        fill_cover as fill_cover,
    )
    from research_intel.export.docx_writer import (
        fill_date as fill_date,
    )
    from research_intel.export.docx_writer import (
        fill_general_info as fill_general_info,
    )
    from research_intel.export.docx_writer import (
        is_label as is_label,
    )
    from research_intel.export.docx_writer import (
        open_template as open_template,
    )
    from research_intel.export.docx_writer import (
        section_anchor as section_anchor,
    )
    from research_intel.export.docx_writer import (
        signature_table as signature_table,
    )
    from research_intel.export.docx_writer import (
        tr_upper as tr_upper,
    )
    from research_intel.export.figstyle import (
        DEFAULT_SYNTHETIC_WATERMARK as DEFAULT_SYNTHETIC_WATERMARK,
    )
    from research_intel.export.figstyle import (
        PALETTE as PALETTE,
    )
    from research_intel.export.figstyle import (
        STYLE as STYLE,
    )
    from research_intel.export.figstyle import (
        TEXT_WIDTH_IN as TEXT_WIDTH_IN,
    )
    from research_intel.export.figstyle import (
        add_synthetic_watermark as add_synthetic_watermark,
    )
    from research_intel.export.figstyle import (
        apply as apply_figstyle,  # noqa: F401
    )
    from research_intel.export.figstyle import (
        save as save_figure,  # noqa: F401
    )
    from research_intel.export.figstyle import (
        turkish_decimal as turkish_decimal,
    )
    from research_intel.export.md_to_docx import (
        build_docx as build_docx,
    )
    from research_intel.export.md_to_docx import (
        parse_frontmatter as parse_frontmatter,
    )
    from research_intel.export.md_to_docx import (
        setup_document as setup_document,
    )
    from research_intel.export.pdf_check import (
        check_pdf as check_pdf,
    )
    from research_intel.export.pdf_check import (
        inspect_pdf_fonts as inspect_pdf_fonts,
    )
    from research_intel.export.pdf_render import (
        SOFFICE_TIMEOUT as SOFFICE_TIMEOUT,
    )
    from research_intel.export.pdf_render import (
        WORD_TIMEOUT as WORD_TIMEOUT,
    )
    from research_intel.export.pdf_render import (
        PdfRenderResult as PdfRenderResult,
    )
    from research_intel.export.pdf_render import (
        render_docx_to_pdf as render_docx_to_pdf,
    )
    from research_intel.export.pdf_render import (
        word_script_path as word_script_path,
    )
    from research_intel.export.prisma_flow import export_prisma_flow as export_prisma_flow
    from research_intel.export.stats import (
        Proportion as Proportion,
    )
    from research_intel.export.stats import (
        association_test as association_test,
    )
    from research_intel.export.stats import (
        cohen_kappa as cohen_kappa,
    )
    from research_intel.export.stats import (
        holm as holm,
    )
    from research_intel.export.stats import (
        mcnemar_test as mcnemar_test,
    )
    from research_intel.export.stats import (
        prf1 as prf1,
    )
    from research_intel.export.stats import (
        wilson_ci as wilson_ci,
    )
    from research_intel.export.stats import (
        worst_case_margin as worst_case_margin,
    )
    from research_intel.export.stats_agreement import (
        gwet_ac1 as gwet_ac1,
    )
    from research_intel.export.stats_agreement import (
        pabak as pabak,
    )
    from research_intel.export.xlsx_matrix import (
        export_matrix_xlsx as export_matrix_xlsx,
    )
    from research_intel.export.xlsx_matrix import (
        export_workspace_matrix_xlsx as export_workspace_matrix_xlsx,
    )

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
