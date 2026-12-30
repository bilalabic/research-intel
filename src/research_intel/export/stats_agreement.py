"""Backward-compatible facade re-exporting agreement statistics from ``core.stats_primitives``."""

from __future__ import annotations

from research_intel.core.stats_primitives import (
    _MAX_CELL,
    KAPPA_PREVALENCE_PARADOX_WARNING,
    PARADOX_MIN_GAP,
    PARADOX_MIN_OBSERVED_AGREEMENT,
    _coerce_count,
    _coerce_table,
    _marginals,
    _paradox_warnings,
    _resolve_table,
    cohen_kappa_table,
    contingency_table,
    gwet_ac1,
    pabak,
)

_REEXPORTED_INTERNAL = (
    _MAX_CELL,
    _coerce_count,
    _coerce_table,
    _marginals,
    _paradox_warnings,
    _resolve_table,
)

__all__ = [
    "KAPPA_PREVALENCE_PARADOX_WARNING",
    "PARADOX_MIN_GAP",
    "PARADOX_MIN_OBSERVED_AGREEMENT",
    "cohen_kappa_table",
    "contingency_table",
    "gwet_ac1",
    "pabak",
]
