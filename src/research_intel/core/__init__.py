"""Shared deterministic core primitives for Research Intelligence Kit.

Uses PEP 562 lazy attribute loading so importing ``research_intel.core`` (or lightweight
submodules like ``core.security``, ``core.text``, or ``core.stats_primitives``) never
eagerly loads ``pydantic``, ``yaml``, ``httpx``, or workspace/provenance machinery,
while preserving full static typing under ``mypy --strict`` via ``if TYPE_CHECKING:``.
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from research_intel.core.cli_envelope import emit_result as emit_result
    from research_intel.core.io_utils import (
        append_jsonl as append_jsonl,
    )
    from research_intel.core.io_utils import (
        configure_utf8_stdio as configure_utf8_stdio,
    )
    from research_intel.core.io_utils import (
        load_structured_input as load_structured_input,
    )
    from research_intel.core.io_utils import (
        read_json as read_json,
    )
    from research_intel.core.io_utils import (
        read_jsonl as read_jsonl,
    )
    from research_intel.core.io_utils import (
        read_text_utf8 as read_text_utf8,
    )
    from research_intel.core.io_utils import (
        sha256_bytes as sha256_bytes,
    )
    from research_intel.core.io_utils import (
        sha256_file as sha256_file,
    )
    from research_intel.core.io_utils import (
        write_json as write_json,
    )
    from research_intel.core.io_utils import (
        write_jsonl as write_jsonl,
    )
    from research_intel.core.io_utils import (
        write_text_utf8 as write_text_utf8,
    )
    from research_intel.core.provenance import (
        export_ai_disclosure as export_ai_disclosure,
    )
    from research_intel.core.provenance import (
        export_prov_jsonld as export_prov_jsonld,
    )
    from research_intel.core.provenance import (
        generate_prov_id as generate_prov_id,
    )
    from research_intel.core.provenance import (
        load_events as load_events,
    )
    from research_intel.core.provenance import (
        record_event as record_event,
    )
    from research_intel.core.security import (
        assert_clean_provenance as assert_clean_provenance,
    )
    from research_intel.core.security import (
        detect_provenance_violations as detect_provenance_violations,
    )
    from research_intel.core.security import (
        redact_secrets as redact_secrets,
    )
    from research_intel.core.security import (
        resolve_safe_path as resolve_safe_path,
    )
    from research_intel.core.security import (
        sanitize_url as sanitize_url,
    )
    from research_intel.core.text import (
        extract_citations as extract_citations,
    )
    from research_intel.core.text import (
        fold_tr as fold_tr,
    )
    from research_intel.core.text import (
        norm_words as norm_words,
    )
    from research_intel.core.text import (
        normalize_doi as normalize_doi,
    )
    from research_intel.core.text import (
        parse_markdown_sections as parse_markdown_sections,
    )
    from research_intel.core.text import (
        parse_pipe_tables as parse_pipe_tables,
    )
    from research_intel.core.text import (
        section_key as section_key,
    )
    from research_intel.core.text import (
        strip_markdown as strip_markdown,
    )
    from research_intel.core.text import (
        text_similarity as text_similarity,
    )
    from research_intel.core.workspace import Workspace as Workspace

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    # cli_envelope
    "emit_result": ("research_intel.core.cli_envelope", "emit_result"),
    # io_utils
    "append_jsonl": ("research_intel.core.io_utils", "append_jsonl"),
    "configure_utf8_stdio": ("research_intel.core.io_utils", "configure_utf8_stdio"),
    "load_structured_input": ("research_intel.core.io_utils", "load_structured_input"),
    "read_json": ("research_intel.core.io_utils", "read_json"),
    "read_jsonl": ("research_intel.core.io_utils", "read_jsonl"),
    "read_text_utf8": ("research_intel.core.io_utils", "read_text_utf8"),
    "sha256_bytes": ("research_intel.core.io_utils", "sha256_bytes"),
    "sha256_file": ("research_intel.core.io_utils", "sha256_file"),
    "write_json": ("research_intel.core.io_utils", "write_json"),
    "write_jsonl": ("research_intel.core.io_utils", "write_jsonl"),
    "write_text_utf8": ("research_intel.core.io_utils", "write_text_utf8"),
    # provenance
    "export_ai_disclosure": ("research_intel.core.provenance", "export_ai_disclosure"),
    "export_prov_jsonld": ("research_intel.core.provenance", "export_prov_jsonld"),
    "generate_prov_id": ("research_intel.core.provenance", "generate_prov_id"),
    "load_events": ("research_intel.core.provenance", "load_events"),
    "record_event": ("research_intel.core.provenance", "record_event"),
    # security
    "assert_clean_provenance": ("research_intel.core.security", "assert_clean_provenance"),
    "detect_provenance_violations": (
        "research_intel.core.security",
        "detect_provenance_violations",
    ),
    "redact_secrets": ("research_intel.core.security", "redact_secrets"),
    "resolve_safe_path": ("research_intel.core.security", "resolve_safe_path"),
    "sanitize_url": ("research_intel.core.security", "sanitize_url"),
    # text
    "extract_citations": ("research_intel.core.text", "extract_citations"),
    "fold_tr": ("research_intel.core.text", "fold_tr"),
    "norm_words": ("research_intel.core.text", "norm_words"),
    "normalize_doi": ("research_intel.core.text", "normalize_doi"),
    "parse_markdown_sections": ("research_intel.core.text", "parse_markdown_sections"),
    "parse_pipe_tables": ("research_intel.core.text", "parse_pipe_tables"),
    "section_key": ("research_intel.core.text", "section_key"),
    "strip_markdown": ("research_intel.core.text", "strip_markdown"),
    "text_similarity": ("research_intel.core.text", "text_similarity"),
    # workspace
    "Workspace": ("research_intel.core.workspace", "Workspace"),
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
