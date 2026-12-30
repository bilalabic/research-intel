"""Clean-room MIT Forensic Metascience Expansion (R23-054, R23-058, Wave 4B).

Backward-compatible facade and top-level structured payload orchestrator over:
    - :mod:`research_intel.audit.forensics_numeric` (DEBIT, Bhatia-Davis, Group-t, ANCHOR,
      duplicate summary stats, shared Decimal/table helpers)
    - :mod:`research_intel.audit.forensics_tortured` (Cabanac et al. 2021 tortured phrases)
    - :mod:`research_intel.audit.forensics_sprite_port` (SPRITE, Carlisle-Stouffer, PORT PSD)

Independent clean-room implementation written strictly from published mathematical
definitions and CC-BY-4.0 scholarly integrity research. Zero LLM API calls, zero
new runtime dependencies (stdlib + lazy ``numpy`` / ``scipy.stats`` only).

Methodological references:
    DEBIT             Heathers, J. A. J., & Brown, N. J. L. (2019). DEBIT: A simple
                      consistency test for binary data. OSF Preprints (osf.io/5vb3u).
    Bhatia-Davis SD   Bhatia, R., & Davis, C. (2000). A better bound on the variance.
                      The American Mathematical Monthly, 107(4), 353-357.
    Group t / SD-SE   Heathers, J. A. J. (2025). An Introduction to Forensic Metascience.
    ANCHOR            Hussey, I. (ANCHOR pooled subgroup variance decomposition).
    Tortured Phrases  Cabanac, G., Labbe, C., & Magazinov, A. (2021). Tortured phrases:
                      A dubious writing style emerging in science (arXiv:2107.06751;
                      Problematic Paper Screener CC-BY-4.0 lexicon).
    SPRITE            Heathers, J. A. J., Anaya, J., van der Zee, T., & Brown, N. J. L.
                      (2018). Recovering data from summary statistics: Sample Parameter
                      Reconstruction via Iterative Techniques (SPRITE). PeerJ Preprints.
    Carlisle-Stouffer Carlisle, J. B. (2017). Data fabrication and other reasons for
                      non-random sampling in 5087 randomised, controlled trials.
                      Anaesthesia, 72(8), 944-952; Bolland et al. (2016/2019).
    PORT (PSD Matrix) Correlation-matrix positive-semidefiniteness (Weyl perturbation
                      bound) and 3x3 Cauchy-Schwarz triangle inequality checks.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any

import research_intel.audit.forensics_numeric as _forensics_numeric
from research_intel.audit.forensics_numeric import _BINARY_CUE_RE as _BINARY_CUE_RE
from research_intel.audit.forensics_numeric import _BODY_RE as _BODY_RE
from research_intel.audit.forensics_numeric import _CELL_LABELED_MSD_RE as _CELL_LABELED_MSD_RE
from research_intel.audit.forensics_numeric import _CELL_PAREN_RE as _CELL_PAREN_RE
from research_intel.audit.forensics_numeric import _CELL_PM_RE as _CELL_PM_RE
from research_intel.audit.forensics_numeric import _CONT_AFTER_RE as _CONT_AFTER_RE
from research_intel.audit.forensics_numeric import _CONT_BEFORE_RE as _CONT_BEFORE_RE
from research_intel.audit.forensics_numeric import _COUNT_OR_PCT_HDR_RE as _COUNT_OR_PCT_HDR_RE
from research_intel.audit.forensics_numeric import _DEC_TOL as _DEC_TOL
from research_intel.audit.forensics_numeric import _EN_HINT_RE as _EN_HINT_RE
from research_intel.audit.forensics_numeric import _EN_THOUSANDS_RE as _EN_THOUSANDS_RE
from research_intel.audit.forensics_numeric import _FENCE_RE as _FENCE_RE
from research_intel.audit.forensics_numeric import _FLOAT_TOL as _FLOAT_TOL
from research_intel.audit.forensics_numeric import _GROUP_T_EXCLUDE_RE as _GROUP_T_EXCLUDE_RE
from research_intel.audit.forensics_numeric import _K_CANDIDATE_CAP as _K_CANDIDATE_CAP
from research_intel.audit.forensics_numeric import _LB as _LB
from research_intel.audit.forensics_numeric import _LITTLE_N_RE as _LITTLE_N_RE
from research_intel.audit.forensics_numeric import _MEAN_RE as _MEAN_RE
from research_intel.audit.forensics_numeric import _METRIC_COL_RE as _METRIC_COL_RE
from research_intel.audit.forensics_numeric import _N_RE as _N_RE
from research_intel.audit.forensics_numeric import _NPCT_LEADING_INT_RE as _NPCT_LEADING_INT_RE
from research_intel.audit.forensics_numeric import _NUM as _NUM
from research_intel.audit.forensics_numeric import _PM_IN_TEXT_RE as _PM_IN_TEXT_RE
from research_intel.audit.forensics_numeric import _SCALE_NPOINT_RE as _SCALE_NPOINT_RE
from research_intel.audit.forensics_numeric import _SCALE_RANGE_RE as _SCALE_RANGE_RE
from research_intel.audit.forensics_numeric import _SD_RE as _SD_RE
from research_intel.audit.forensics_numeric import _SE_MENTION_RE as _SE_MENTION_RE
from research_intel.audit.forensics_numeric import _SUBTOTAL_RE as _SUBTOTAL_RE
from research_intel.audit.forensics_numeric import _SUM_SCORE_CUE_RE as _SUM_SCORE_CUE_RE
from research_intel.audit.forensics_numeric import _TBL_MEAN_HDR_RE as _TBL_MEAN_HDR_RE
from research_intel.audit.forensics_numeric import _TBL_N_HDR_RE as _TBL_N_HDR_RE
from research_intel.audit.forensics_numeric import _TBL_SD_HDR_RE as _TBL_SD_HDR_RE
from research_intel.audit.forensics_numeric import _TOTAL_LABEL_RE as _TOTAL_LABEL_RE
from research_intel.audit.forensics_numeric import _TR_HINT_RE as _TR_HINT_RE
from research_intel.audit.forensics_numeric import _TR_THOUSANDS_RE as _TR_THOUSANDS_RE
from research_intel.audit.forensics_numeric import _UL as _UL
from research_intel.audit.forensics_numeric import (
    FORENSICS_CHECKS,
    FORENSICS_REMEDIATION,
    anchor_variance_check,
    bhatia_davis_check,
    debit_check,
    group_t_recalc_check,
    scan_anchor_tables,
    scan_bhatia_davis_text,
    scan_debit_text,
    scan_duplicate_summary_tuples,
    scan_group_t_text,
)
from research_intel.audit.forensics_numeric import SEVERITY_ERROR as SEVERITY_ERROR
from research_intel.audit.forensics_numeric import SEVERITY_INFO as SEVERITY_INFO
from research_intel.audit.forensics_numeric import SEVERITY_WARNING as SEVERITY_WARNING
from research_intel.audit.forensics_numeric import VALID_ROUNDING as VALID_ROUNDING
from research_intel.audit.forensics_numeric import Severity as Severity
from research_intel.audit.forensics_numeric import (
    _blank_fences_and_comments as _blank_fences_and_comments,
)
from research_intel.audit.forensics_numeric import _blank_segment as _blank_segment
from research_intel.audit.forensics_numeric import _clean_cell as _clean_cell
from research_intel.audit.forensics_numeric import _debit_find_candidates as _debit_find_candidates
from research_intel.audit.forensics_numeric import _debit_sd_matches_k as _debit_sd_matches_k
from research_intel.audit.forensics_numeric import _dec_str as _dec_str
from research_intel.audit.forensics_numeric import _decimals_of as _decimals_of
from research_intel.audit.forensics_numeric import _detect_lang_local as _detect_lang_local
from research_intel.audit.forensics_numeric import _eval_two_sample_t as _eval_two_sample_t
from research_intel.audit.forensics_numeric import _excerpt as _excerpt
from research_intel.audit.forensics_numeric import _extract_cell_msd as _extract_cell_msd
from research_intel.audit.forensics_numeric import (
    _extract_group_tuples_for_t as _extract_group_tuples_for_t,
)
from research_intel.audit.forensics_numeric import (
    _extract_inferred_scale_bounds as _extract_inferred_scale_bounds,
)
from research_intel.audit.forensics_numeric import _fmt_opt_float as _fmt_opt_float
from research_intel.audit.forensics_numeric import _half_ulp_of as _half_ulp_of
from research_intel.audit.forensics_numeric import _is_mean_header as _is_mean_header
from research_intel.audit.forensics_numeric import _is_sd_header as _is_sd_header
from research_intel.audit.forensics_numeric import _is_separator_row as _is_separator_row
from research_intel.audit.forensics_numeric import _iter_para_n_m_sd as _iter_para_n_m_sd
from research_intel.audit.forensics_numeric import _LineIndex as _LineIndex
from research_intel.audit.forensics_numeric import _make_finding as _make_finding
from research_intel.audit.forensics_numeric import _min_between_ss as _min_between_ss
from research_intel.audit.forensics_numeric import _nearest_match as _nearest_match
from research_intel.audit.forensics_numeric import _numpy as _numpy
from research_intel.audit.forensics_numeric import _paragraph_spans as _paragraph_spans
from research_intel.audit.forensics_numeric import _parse_dec as _parse_dec
from research_intel.audit.forensics_numeric import (
    _parse_pipe_tables_local as _parse_pipe_tables_local,
)
from research_intel.audit.forensics_numeric import _parse_pos_int_tok as _parse_pos_int_tok
from research_intel.audit.forensics_numeric import _parse_subgroup_entry as _parse_subgroup_entry
from research_intel.audit.forensics_numeric import _ParsedDec as _ParsedDec
from research_intel.audit.forensics_numeric import _quantize_dec as _quantize_dec
from research_intel.audit.forensics_numeric import _safe_float as _safe_float
from research_intel.audit.forensics_numeric import _scipy_stats as _scipy_stats
from research_intel.audit.forensics_numeric import _SimplePipeTable as _SimplePipeTable
from research_intel.audit.forensics_numeric import _split_cells as _split_cells
from research_intel.audit.forensics_numeric import _tie_ok as _tie_ok
from research_intel.audit.forensics_numeric import _to_decimal as _to_decimal
from research_intel.audit.forensics_numeric import _validate_pos_int as _validate_pos_int
from research_intel.audit.forensics_numeric import _validate_rounding as _validate_rounding
from research_intel.audit.forensics_sprite_port import _ARM_HEADER_N_RE as _ARM_HEADER_N_RE
from research_intel.audit.forensics_sprite_port import _BLANK_CELL_TOKENS as _BLANK_CELL_TOKENS
from research_intel.audit.forensics_sprite_port import _CORR_CTX_RE as _CORR_CTX_RE
from research_intel.audit.forensics_sprite_port import (
    _CORR_DESC_SKIP_HDR_RE as _CORR_DESC_SKIP_HDR_RE,
)
from research_intel.audit.forensics_sprite_port import _CORR_NUM_HDR_RE as _CORR_NUM_HDR_RE
from research_intel.audit.forensics_sprite_port import (
    _CORR_ROW_NUM_PREFIX_RE as _CORR_ROW_NUM_PREFIX_RE,
)
from research_intel.audit.forensics_sprite_port import _CORR_STARS_RE as _CORR_STARS_RE
from research_intel.audit.forensics_sprite_port import _DIAG_RELIABILITY_RE as _DIAG_RELIABILITY_RE
from research_intel.audit.forensics_sprite_port import _NON_CORR_CTX_RE as _NON_CORR_CTX_RE
from research_intel.audit.forensics_sprite_port import _PAIRWISE_DEL_RE as _PAIRWISE_DEL_RE
from research_intel.audit.forensics_sprite_port import _RCT_BASELINE_CTX_RE as _RCT_BASELINE_CTX_RE
from research_intel.audit.forensics_sprite_port import (
    _SPRITE_EXACT_SUM_SPAN as _SPRITE_EXACT_SUM_SPAN,
)
from research_intel.audit.forensics_sprite_port import (
    _SPRITE_LARGE_N_SUM_SAMPLES as _SPRITE_LARGE_N_SUM_SAMPLES,
)
from research_intel.audit.forensics_sprite_port import _SPRITE_STALL_CAP as _SPRITE_STALL_CAP
from research_intel.audit.forensics_sprite_port import _SPRITE_TEXT_MAX_N as _SPRITE_TEXT_MAX_N
from research_intel.audit.forensics_sprite_port import (
    _TABLE_CAPTION_START_RE as _TABLE_CAPTION_START_RE,
)
from research_intel.audit.forensics_sprite_port import (
    CARLISLE_CORRELATION_CAVEAT,
    CarlisleStoufferResult,
    PortMatrixResult,
    SpriteResult,
    carlisle_stouffer_check,
    port_matrix_check,
    scan_carlisle_stouffer_tables,
    scan_port_tables,
    scan_sprite_text,
    sprite_check,
)
from research_intel.audit.forensics_sprite_port import _apply_sprite_swap as _apply_sprite_swap
from research_intel.audit.forensics_sprite_port import (
    _baseline_groups_p_value as _baseline_groups_p_value,
)
from research_intel.audit.forensics_sprite_port import (
    _clean_table_own_context as _clean_table_own_context,
)
from research_intel.audit.forensics_sprite_port import (
    _counts_to_sorted_tuple as _counts_to_sorted_tuple,
)
from research_intel.audit.forensics_sprite_port import (
    _extract_markdown_corr_matrix as _extract_markdown_corr_matrix,
)
from research_intel.audit.forensics_sprite_port import (
    _is_eisenstein_norm_local as _is_eisenstein_norm_local,
)
from research_intel.audit.forensics_sprite_port import _is_integer_bound as _is_integer_bound
from research_intel.audit.forensics_sprite_port import _is_pipe_line as _is_pipe_line
from research_intel.audit.forensics_sprite_port import (
    _parse_carlisle_variable as _parse_carlisle_variable,
)
from research_intel.audit.forensics_sprite_port import _parse_corr_entry as _parse_corr_entry
from research_intel.audit.forensics_sprite_port import _sprite_c_matches_sd as _sprite_c_matches_sd
from research_intel.audit.forensics_sprite_port import (
    _sprite_discrete_c_extrema as _sprite_discrete_c_extrema,
)
from research_intel.audit.forensics_sprite_port import (
    _sprite_feasible_c_interval as _sprite_feasible_c_interval,
)
from research_intel.audit.forensics_sprite_port import _sprite_init_counts as _sprite_init_counts
from research_intel.audit.forensics_sprite_port import (
    _sprite_solution_stats as _sprite_solution_stats,
)
from research_intel.audit.forensics_sprite_port import _sprite_sum_bounds as _sprite_sum_bounds
from research_intel.audit.forensics_sprite_port import (
    _sprite_sum_matches_mean as _sprite_sum_matches_mean,
)
from research_intel.audit.forensics_sprite_port import _validate_int_bound as _validate_int_bound
from research_intel.audit.forensics_tortured import _MAX_TORTURED_FINDINGS as _MAX_TORTURED_FINDINGS
from research_intel.audit.forensics_tortured import _NORM_SEP_RE as _NORM_SEP_RE
from research_intel.audit.forensics_tortured import _SEP_TOKEN as _SEP_TOKEN
from research_intel.audit.forensics_tortured import _TORTURED_LOOKUP as _TORTURED_LOOKUP
from research_intel.audit.forensics_tortured import _TORTURED_PHRASE_RE as _TORTURED_PHRASE_RE
from research_intel.audit.forensics_tortured import (
    TORTURED_PHRASES_LEXICON,
    scan_tortured_phrases,
)
from research_intel.audit.forensics_tortured import _build_word_trie_regex as _build_word_trie_regex

# ---------------------------------------------------------------------------
# Structured JSON/YAML Payload Orchestrator
# ---------------------------------------------------------------------------


def _as_item_list(raw: Any, section: str) -> list[dict[str, Any]]:
    if raw is None:
        return []
    if isinstance(raw, Mapping):
        return [dict(raw)]
    if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
        out: list[dict[str, Any]] = []
        for idx, elem in enumerate(raw):
            if not isinstance(elem, Mapping):
                raise ValueError(f"Forensics payload '{section}[{idx}]' must be a JSON object.")
            out.append(dict(elem))
        return out
    raise ValueError(f"Forensics payload '{section}' must be a JSON object or array of objects.")


def audit_forensics_payload(
    payload: Mapping[str, Any],
    *,
    checks: Sequence[str] | None = None,
    rounding: str = "up_or_down",
    items: int = 1,
    scale_min: int | float | Decimal | None = None,
    scale_max: int | float | Decimal | None = None,
    doc: str = "<input>",
) -> dict[str, Any]:
    """Audit structured JSON/YAML payload for direct SPRITE, Carlisle-Stouffer & PORT checks."""
    if not isinstance(payload, Mapping):
        raise ValueError("Forensics input payload must be a JSON/YAML object.")
    known_keys = {"sprite", "carlisle_stouffer", "carlisle", "port", "correlation_matrices"}
    present = [k for k in payload if k in known_keys]
    if not present:
        raise ValueError(
            "Forensics input payload must contain at least one of: "
            "'sprite', 'carlisle_stouffer' (or 'carlisle'), 'port' (or 'correlation_matrices')."
        )

    active = set(checks) if checks is not None else {"sprite", "carlisle_stouffer", "port"}
    findings: list[dict[str, Any]] = []
    results: dict[str, list[dict[str, Any]]] = {
        "sprite": [],
        "carlisle_stouffer": [],
        "port": [],
    }

    if "sprite" in active and "sprite" in payload:
        for idx, entry in enumerate(_as_item_list(payload.get("sprite"), "sprite")):
            label = str(entry.get("label") or f"sprite[{idx}]")
            if "mean" not in entry or "sd" not in entry or "n" not in entry:
                raise ValueError(f"{label}: requires 'mean', 'sd', and 'n'.")
            lo_val = entry.get("scale_min", scale_min)
            hi_val = entry.get("scale_max", scale_max)
            if lo_val is None or hi_val is None:
                raise ValueError(
                    f"{label}: requires 'scale_min' and 'scale_max' (in payload or CLI flags)."
                )
            s_res = sprite_check(
                entry["mean"],
                entry["sd"],
                entry["n"],
                lo_val,
                hi_val,
                items=entry.get("items", items),
                max_solutions=entry.get("max_solutions", 5),
                max_iterations=entry.get("max_iterations", 2000),
                max_restarts=entry.get("max_restarts", 12),
                seed=entry.get("seed", 2209),
                ddof=entry.get("ddof", 1),
                rounding=str(entry.get("rounding", rounding)),
            )
            results["sprite"].append({"label": label, **s_res.to_dict()})
            if s_res.status == "impossible_precheck":
                findings.append(
                    _make_finding(
                        "FORENSICS_SPRITE_IMPOSSIBLE",
                        SEVERITY_ERROR,
                        "sprite",
                        f"SPRITE ({label}): (M = {s_res.mean}, SD = {s_res.sd}, n = {s_res.n}) "
                        f"is mathematically impossible on [{s_res.scale_min}, {s_res.scale_max}] "
                        f"({s_res.reason}).",
                        doc=doc,
                        excerpt=label,
                        details={"label": label, **s_res.to_dict()},
                    )
                )
            elif s_res.status == "no_solution_found":
                findings.append(
                    _make_finding(
                        "FORENSICS_SPRITE_NO_SOLUTION",
                        SEVERITY_WARNING,
                        "sprite",
                        f"SPRITE ({label}): no bounded integer solution found within search "
                        f"budget for (M = {s_res.mean}, SD = {s_res.sd}, n = {s_res.n}).",
                        doc=doc,
                        excerpt=label,
                        details={"label": label, **s_res.to_dict()},
                    )
                )

    if "carlisle_stouffer" in active:
        cs_items = _as_item_list(payload.get("carlisle_stouffer"), "carlisle_stouffer")
        cs_items.extend(_as_item_list(payload.get("carlisle"), "carlisle"))
        for idx, entry in enumerate(cs_items):
            label = str(entry.get("label") or f"carlisle_stouffer[{idx}]")
            cs_res = carlisle_stouffer_check(
                p_values=entry.get("p_values"),
                variables=entry.get("variables"),
                method=entry.get("method", "welch"),
                low_threshold=entry.get("low_threshold", 0.0001),
                high_threshold=entry.get("high_threshold", 0.9999),
                clamp_eps=entry.get("clamp_eps", 1e-15),
            )
            results["carlisle_stouffer"].append({"label": label, **cs_res.to_dict()})
            if cs_res.status == "too_similar":
                findings.append(
                    _make_finding(
                        "FORENSICS_CARLISLE_TOO_SIMILAR",
                        SEVERITY_WARNING,
                        "carlisle_stouffer",
                        f"Carlisle-Stouffer ({label}): {cs_res.k} baseline variables are "
                        f"unusually similar (Z = {cs_res.z_stouffer:.3f}, "
                        f"p = {cs_res.p_stouffer:.6f}). {CARLISLE_CORRELATION_CAVEAT}",
                        doc=doc,
                        excerpt=label,
                        details={"label": label, **cs_res.to_dict()},
                    )
                )
            elif cs_res.status == "too_different":
                findings.append(
                    _make_finding(
                        "FORENSICS_CARLISLE_TOO_DIFFERENT",
                        SEVERITY_WARNING,
                        "carlisle_stouffer",
                        f"Carlisle-Stouffer ({label}): {cs_res.k} baseline variables are "
                        f"unusually divergent (Z = {cs_res.z_stouffer:.3f}, "
                        f"p = {cs_res.p_stouffer:.6g}). {CARLISLE_CORRELATION_CAVEAT}",
                        doc=doc,
                        excerpt=label,
                        details={"label": label, **cs_res.to_dict()},
                    )
                )

    if "port" in active:
        port_items = _as_item_list(payload.get("port"), "port")
        port_items.extend(
            _as_item_list(payload.get("correlation_matrices"), "correlation_matrices")
        )
        for idx, entry in enumerate(port_items):
            label = str(entry.get("label") or f"port[{idx}]")
            if "matrix" not in entry:
                raise ValueError(f"{label}: requires 'matrix' (2D square array).")
            p_res = port_matrix_check(
                entry["matrix"],
                labels=entry.get("labels"),
                decimals=entry.get("decimals"),
                tol=entry.get("tol", 1e-9),
            )
            results["port"].append({"label": label, **p_res.to_dict()})
            if p_res.status in {"non_psd", "impossible"}:
                min_e = _fmt_opt_float(p_res.min_eigenvalue, digits=4)
                findings.append(
                    _make_finding(
                        "FORENSICS_PORT_NON_PSD",
                        SEVERITY_ERROR,
                        "port",
                        f"PORT ({label}): {p_res.k}x{p_res.k} correlation matrix is non-PSD / "
                        f"impossible (lambda_min = {min_e}, Weyl tol = {p_res.weyl_bound:.4f}, "
                        f"triangle violations = {len(p_res.triangle_violations)}).",
                        doc=doc,
                        excerpt=label,
                        details={"label": label, **p_res.to_dict()},
                    )
                )
            elif p_res.status == "asymmetric":
                findings.append(
                    _make_finding(
                        "FORENSICS_PORT_ASYMMETRIC",
                        SEVERITY_WARNING,
                        "port",
                        f"PORT ({label}): {p_res.k}x{p_res.k} correlation matrix has "
                        f"{len(p_res.asymmetry_violations)} asymmetric contradiction(s).",
                        doc=doc,
                        excerpt=label,
                        details={"label": label, **p_res.to_dict()},
                    )
                )

    return {
        "findings": findings,
        "results": results,
        "counters": {
            "sprite_checked": len(results["sprite"]),
            "carlisle_stouffer_checked": len(results["carlisle_stouffer"]),
            "port_checked": len(results["port"]),
        },
    }


_DYNAMIC_NUMERIC_EXPORTS: frozenset[str] = frozenset({"_NUMPY", "_SCIPY_STATS"})


def __getattr__(name: str) -> Any:
    if name in _DYNAMIC_NUMERIC_EXPORTS:
        return getattr(_forensics_numeric, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals()) | _DYNAMIC_NUMERIC_EXPORTS)


__all__ = [
    "CARLISLE_CORRELATION_CAVEAT",
    "FORENSICS_CHECKS",
    "FORENSICS_REMEDIATION",
    "TORTURED_PHRASES_LEXICON",
    "CarlisleStoufferResult",
    "PortMatrixResult",
    "SpriteResult",
    "anchor_variance_check",
    "audit_forensics_payload",
    "bhatia_davis_check",
    "carlisle_stouffer_check",
    "debit_check",
    "group_t_recalc_check",
    "port_matrix_check",
    "scan_anchor_tables",
    "scan_bhatia_davis_text",
    "scan_carlisle_stouffer_tables",
    "scan_debit_text",
    "scan_duplicate_summary_tuples",
    "scan_group_t_text",
    "scan_port_tables",
    "scan_sprite_text",
    "scan_tortured_phrases",
    "sprite_check",
]
