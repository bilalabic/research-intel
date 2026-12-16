"""Shared deterministic core primitives for Research Intelligence Kit."""

from __future__ import annotations

from research_intel.core.cli_envelope import emit_result
from research_intel.core.io_utils import (
    append_jsonl,
    configure_utf8_stdio,
    load_structured_input,
    read_json,
    read_jsonl,
    read_text_utf8,
    sha256_bytes,
    sha256_file,
    write_json,
    write_jsonl,
    write_text_utf8,
)
from research_intel.core.provenance import (
    export_ai_disclosure,
    export_prov_jsonld,
    generate_prov_id,
    load_events,
    record_event,
)
from research_intel.core.security import (
    assert_clean_provenance,
    detect_provenance_violations,
    redact_secrets,
    resolve_safe_path,
    sanitize_url,
)
from research_intel.core.text import (
    extract_citations,
    fold_tr,
    norm_words,
    normalize_doi,
    parse_markdown_sections,
    parse_pipe_tables,
    section_key,
    strip_markdown,
    text_similarity,
)
from research_intel.core.workspace import Workspace

__all__ = [
    "Workspace",
    "append_jsonl",
    "assert_clean_provenance",
    "configure_utf8_stdio",
    "detect_provenance_violations",
    "emit_result",
    "export_ai_disclosure",
    "export_prov_jsonld",
    "extract_citations",
    "fold_tr",
    "generate_prov_id",
    "load_events",
    "load_structured_input",
    "norm_words",
    "normalize_doi",
    "parse_markdown_sections",
    "parse_pipe_tables",
    "read_json",
    "read_jsonl",
    "read_text_utf8",
    "record_event",
    "redact_secrets",
    "resolve_safe_path",
    "sanitize_url",
    "section_key",
    "sha256_bytes",
    "sha256_file",
    "strip_markdown",
    "text_similarity",
    "write_json",
    "write_jsonl",
    "write_text_utf8",
]
