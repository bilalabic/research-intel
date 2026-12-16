"""Deterministic capability gates, Layer B entailment bridge, lint, consistency, and privacy."""

from research_intel.audit.capability_gates import evaluate_gates
from research_intel.audit.consistency import (
    DEFAULT_SECTION_EQUIVALENCE_MAP,
    check_consistency,
    detect_synthetic_leaks,
    extract_section_metrics,
)
from research_intel.audit.docx_audit import check_docx_report
from research_intel.audit.entailment import (
    BLOCKING_ENTAILMENT_VERDICTS,
    EntailmentBlockedError,
    EntailmentError,
    compute_packet_sha256,
    prepare_entailment,
    record_entailment,
    wrap_untrusted_excerpt,
)
from research_intel.audit.privacy import (
    VALID_PRIVACY_SCOPES,
    scan_provenance,
    scan_text_privacy,
    scan_workspace_privacy,
)
from research_intel.audit.writing_lint import (
    check_writing,
    lint_markdown_text,
    resolve_writing_locale,
    strip_noise,
)

__all__ = [
    "BLOCKING_ENTAILMENT_VERDICTS",
    "DEFAULT_SECTION_EQUIVALENCE_MAP",
    "EntailmentBlockedError",
    "EntailmentError",
    "VALID_PRIVACY_SCOPES",
    "check_consistency",
    "check_docx_report",
    "check_writing",
    "compute_packet_sha256",
    "detect_synthetic_leaks",
    "evaluate_gates",
    "extract_section_metrics",
    "lint_markdown_text",
    "prepare_entailment",
    "record_entailment",
    "resolve_writing_locale",
    "scan_provenance",
    "scan_text_privacy",
    "scan_workspace_privacy",
    "strip_noise",
    "wrap_untrusted_excerpt",
]
