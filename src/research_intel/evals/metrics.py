"""Deterministic evaluation metrics engine for ADR-013 (L2/L3 gates, pass@k/pass^k, kappa).

Implements:
- ``pass_at_k``: exact unbiased estimator ``1 - comb(n - c, k) / comb(n, k)``
  (Chen et al., 2021; Anthropic Demystifying Evals, Jan 2026).
- ``pass_hat_k``: tau-bench reliability metric ``(c / n) ** k`` (default, matching
  ``0.75 ** 3 = 0.421875``) with optional exact hypergeometric finite-sample
  estimator ``comb(c, k) / comb(n, k)`` via ``estimator="unbiased"``
  (Yao et al., 2024, arXiv:2406.12045).
- ``citation_metrics``: ALCE / DeepResearch Bench FACT / VeriScore citation
  precision, recall, unsupported claim rate, fabricated DOI rate, and optional
  reviewer catch rate.
- ``judge_calibration_kappa``: unweighted Cohen's kappa wrapper verifying the
  locked ADR-013 human-judge calibration gate (``kappa >= 0.80``).
- ``evaluate_l3_gates``: fail-closed evaluator against all locked ADR-013 L3
  release thresholds.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from typing import Any, Literal

from research_intel.export.stats import cohen_kappa
from research_intel.schemas.common import ExitCode

# Locked ADR-013 L3 release thresholds (see docs/architecture/07-testing-and-benchmark-strategy.md).
ADR013_L3_THRESHOLDS: dict[str, dict[str, Any]] = {
    "pass_hat_3": {"op": ">=", "threshold": 0.90},
    "citation_precision": {"op": ">=", "threshold": 0.95},
    "citation_recall": {"op": ">=", "threshold": 0.90},
    "unsupported_claim_rate": {"op": "<=", "threshold": 0.02},
    "fabricated_doi_rate": {"op": "==", "threshold": 0.0},
    "mast_failure_rate": {"op": "<", "threshold": 0.05},
    "judge_kappa": {"op": ">=", "threshold": 0.80},
}

ADR013_OPTIONAL_THRESHOLDS: dict[str, dict[str, Any]] = {
    "reviewer_catch_rate": {"op": ">=", "threshold": 0.85},
    "race_rubric_score": {"op": ">=", "threshold": 0.85},
    "pass_at_3": {"op": ">=", "threshold": 0.95},
    "semantic_adversarial_catch_rate": {"op": ">=", "threshold": 0.95},
}

_SUMMARY_KEY_ALIASES: dict[str, tuple[str, ...]] = {
    "pass_hat_3": ("pass_hat_3", "pass_pow_3", "gate_and_schema_pass_pow_3"),
    "citation_precision": ("citation_precision",),
    "citation_recall": ("citation_recall",),
    "unsupported_claim_rate": ("unsupported_claim_rate",),
    "fabricated_doi_rate": ("fabricated_doi_rate",),
    "mast_failure_rate": ("mast_failure_rate", "mast_trajectory_fault_rate"),
    "judge_kappa": ("judge_kappa", "kappa"),
    "reviewer_catch_rate": ("reviewer_catch_rate", "reviewer_critic_catch_rate"),
    "race_rubric_score": ("race_rubric_score", "race_like_rubric_score"),
    "pass_at_3": ("pass_at_3", "synthesis_pass_at_3"),
    "semantic_adversarial_catch_rate": ("semantic_adversarial_catch_rate",),
}

_FABRICATED_PREFIXES: tuple[str, ...] = (
    "fabricated:",
    "fake:",
    "invalid:",
    "unverified:",
    "hallucinated:",
)

_SUPPORTED_STR_VALUES: frozenset[str] = frozenset(
    {"supported", "partially_supported", "true", "yes", "1", "pass", "passed"}
)


def _validate_trial_counts(n: int, c: int, k: int, *, require_k_le_n: bool) -> None:
    if isinstance(n, bool) or isinstance(c, bool) or isinstance(k, bool):
        raise ValueError("Trial counts n, c, k must be integers, not booleans.")
    if n < 1:
        raise ValueError(f"Total trials n must be >= 1, got {n}.")
    if c < 0 or c > n:
        raise ValueError(f"Successful trials c must satisfy 0 <= c <= n ({n}), got {c}.")
    if k < 1:
        raise ValueError(f"k must be >= 1, got {k}.")
    if require_k_le_n and k > n:
        raise ValueError(f"k must satisfy 1 <= k <= n ({n}), got {k}.")


def pass_at_k(n: int, c: int, k: int) -> float:
    """Exact unbiased ``pass@k`` estimator: ``1 - comb(n - c, k) / comb(n, k)``.

    Measures *capability*: the probability that at least one of ``k`` trials
    drawn without replacement from ``n`` trials (with ``c`` successes) passes.
    """
    _validate_trial_counts(n, c, k, require_k_le_n=True)
    if n - c < k:
        return 1.0
    if c == 0:
        return 0.0
    return float(1.0 - (math.comb(n - c, k) / math.comb(n, k)))


def pass_hat_k(
    n: int,
    c: int,
    k: int,
    *,
    estimator: Literal["plugin", "unbiased"] = "plugin",
) -> float:
    """Tau-bench reliability metric ``pass^k`` (probability that all ``k`` trials pass).

    Parameters
    ----------
    n:
        Total evaluated trials (``n >= 1``).
    c:
        Number of passing trials (``0 <= c <= n``).
    k:
        Number of consecutive independent trials required to pass (``k >= 1``).
    estimator:
        - ``"plugin"`` (default): i.i.d. tau-bench reliability ``(c / n) ** k``.
          Matches the canonical tau-bench example ``0.75 ** 3 == 0.421875`` for
          any ``(n, c)`` with ``c / n == 0.75`` (e.g., ``n=4, c=3, k=3``).
        - ``"unbiased"``: exact hypergeometric finite-sample estimator
          ``comb(c, k) / comb(n, k)`` (requires ``k <= n``; returns ``0.0`` when
          ``c < k``).
    """
    if estimator not in ("plugin", "unbiased"):
        raise ValueError(f"Unknown estimator {estimator!r}; expected 'plugin' or 'unbiased'.")
    _validate_trial_counts(n, c, k, require_k_le_n=(estimator == "unbiased"))
    if estimator == "plugin":
        return float((c / n) ** k)
    if c < k:
        return 0.0
    return float(math.comb(c, k) / math.comb(n, k))


def _norm_id(value: object) -> str:
    return str(value).strip().lower()


def _parse_supported_flag(flag: Any) -> bool:
    if isinstance(flag, bool):
        return flag
    if isinstance(flag, (int, float)):
        if isinstance(flag, float) and (math.isnan(flag) or math.isinf(flag)):
            raise ValueError(f"Unsupported non-finite numeric flag value: {flag!r}")
        return bool(flag)
    if isinstance(flag, str):
        return flag.strip().lower() in _SUPPORTED_STR_VALUES
    raise ValueError(f"Unsupported flag value: {flag!r}")


def _is_tagged_fabricated(citation: str) -> bool:
    return any(citation.startswith(prefix) for prefix in _FABRICATED_PREFIXES)


def citation_metrics(
    predicted_citations: Sequence[str],
    gold_citations: Sequence[str],
    supported_flags: Sequence[bool | str | int],
    *,
    fabricated_citations: Sequence[str] | None = None,
    verified_citations: Sequence[str] | None = None,
    fabricated_count: int | None = None,
    caught_defects: int | Sequence[str] | None = None,
    total_defects: int | Sequence[str] | None = None,
) -> dict[str, Any]:
    """Compute ALCE / FACT / VeriScore citation quality and grounding metrics.

    Metrics and locked ADR-013 release gates:
    - ``citation_precision`` (``>= 0.95``)
    - ``citation_recall`` (``>= 0.90``)
    - ``unsupported_claim_rate`` (``<= 0.02``)
    - ``fabricated_doi_rate`` (``== 0.0``)
    - ``reviewer_catch_rate`` (``>= 0.85``, computed when defect inputs are supplied)
    """
    pred_norm = [_norm_id(item) for item in predicted_citations if str(item).strip()]
    gold_norm = [_norm_id(item) for item in gold_citations if str(item).strip()]
    gold_set = set(gold_norm)
    flags = [_parse_supported_flag(item) for item in supported_flags]

    aligned_with_pred = len(flags) == len(pred_norm) and len(pred_norm) > 0

    if not pred_norm:
        precision = 1.0 if not gold_set else 0.0
        recall = 1.0 if not gold_set else 0.0
        effective_citations = 0
    elif aligned_with_pred:
        tp_pred = sum(
            1
            for cit, ok in zip(pred_norm, flags, strict=True)
            if ok and (not gold_set or cit in gold_set)
        )
        precision = tp_pred / len(pred_norm)
        recalled_gold = {
            cit for cit, ok in zip(pred_norm, flags, strict=True) if ok and cit in gold_set
        }
        recall = (len(recalled_gold) / len(gold_set)) if gold_set else 1.0
        effective_citations = len(recalled_gold)
    elif flags:
        # N claims citing M papers (len(flags) != len(pred_norm)): weight citation precision
        # and recall by the verified claim support ratio instead of ignoring supported_flags.
        support_rate = sum(1 for ok in flags if ok) / len(flags)
        tp_pred = sum(1 for cit in pred_norm if not gold_set or cit in gold_set)
        recalled_gold = {cit for cit in pred_norm if cit in gold_set}
        raw_precision = tp_pred / len(pred_norm)
        raw_recall = (len(recalled_gold) / len(gold_set)) if gold_set else 1.0
        precision = raw_precision * support_rate
        recall = raw_recall * support_rate
        effective_citations = round(len(recalled_gold) * support_rate)
    else:
        # Fail-closed: non-empty predicted citations with zero support flags cannot pass as grounded
        precision = 0.0
        recall = 0.0
        effective_citations = 0

    f1 = (
        (2.0 * precision * recall / (precision + recall))
        if (precision + recall) > 0.0
        else 0.0
    )

    if flags:
        unsupported_count = sum(1 for ok in flags if not ok)
        unsupported_claim_rate = unsupported_count / len(flags)
    elif pred_norm:
        unsupported_count = len(pred_norm)
        unsupported_claim_rate = 1.0
    else:
        unsupported_count = 0
        unsupported_claim_rate = 0.0

    # Fabricated DOI rate (zero tolerance == 0.0)
    if fabricated_count is not None:
        if isinstance(fabricated_count, bool) or fabricated_count < 0:
            raise ValueError(
                f"fabricated_count must be a non-negative int, got {fabricated_count!r}."
            )
        fab_count = int(fabricated_count)
        denom = max(len(pred_norm), fab_count, 1)
        fabricated_doi_rate = 0.0 if fab_count == 0 else fab_count / denom
    elif fabricated_citations is not None:
        fab_set = {_norm_id(item) for item in fabricated_citations if str(item).strip()}
        if pred_norm:
            fab_count = sum(1 for cit in pred_norm if cit in fab_set or _is_tagged_fabricated(cit))
            if fab_count == 0 and fab_set:
                fab_count = len(fab_set)
            fabricated_doi_rate = fab_count / max(len(pred_norm), fab_count)
        else:
            fab_count = len(fab_set)
            fabricated_doi_rate = 1.0 if fab_count > 0 else 0.0
    elif verified_citations is not None:
        verified_set = {_norm_id(item) for item in verified_citations if str(item).strip()}
        fab_count = sum(
            1
            for cit in pred_norm
            if cit not in verified_set and cit not in gold_set
        )
        fabricated_doi_rate = (fab_count / len(pred_norm)) if pred_norm else 0.0
    else:
        fab_count = sum(1 for cit in pred_norm if _is_tagged_fabricated(cit))
        fabricated_doi_rate = (fab_count / len(pred_norm)) if pred_norm else 0.0

    # Reviewer catch rate (>= 0.85) when defect inputs are provided
    reviewer_catch_rate: float | None = None
    if caught_defects is not None or total_defects is not None:
        if caught_defects is None or total_defects is None:
            raise ValueError("Provide both caught_defects and total_defects together.")
        if isinstance(total_defects, int) and not isinstance(total_defects, bool):
            if not isinstance(caught_defects, int) or isinstance(caught_defects, bool):
                raise ValueError("caught_defects must be int when total_defects is int.")
            if total_defects <= 0:
                raise ValueError("total_defects must be > 0.")
            if caught_defects < 0 or caught_defects > total_defects:
                raise ValueError(
                    f"caught_defects must satisfy 0 <= caught <= {total_defects}, "
                    f"got {caught_defects}."
                )
            reviewer_catch_rate = caught_defects / total_defects
        else:
            if isinstance(caught_defects, int) or isinstance(total_defects, int):
                raise ValueError("caught_defects and total_defects must both be sequences or ints.")
            total_set = {_norm_id(d) for d in total_defects if str(d).strip()}
            if not total_set:
                raise ValueError("total_defects sequence must be non-empty.")
            caught_set = {_norm_id(d) for d in caught_defects if str(d).strip()}
            reviewer_catch_rate = len(caught_set & total_set) / len(total_set)

    gates: dict[str, bool] = {
        "citation_precision": precision >= 0.95,
        "citation_recall": recall >= 0.90,
        "unsupported_claim_rate": unsupported_claim_rate <= 0.02,
        "fabricated_doi_rate": fabricated_doi_rate == 0.0,
    }
    if reviewer_catch_rate is not None:
        gates["reviewer_catch_rate"] = reviewer_catch_rate >= 0.85

    return {
        "predicted_count": len(pred_norm),
        "gold_count": len(gold_set),
        "effective_citations": effective_citations,
        "claims_evaluated": len(flags),
        "unsupported_claims": unsupported_count,
        "fabricated_count": fab_count,
        "citation_precision": float(precision),
        "citation_recall": float(recall),
        "citation_f1": float(f1),
        "unsupported_claim_rate": float(unsupported_claim_rate),
        "fabricated_doi_rate": float(fabricated_doi_rate),
        "reviewer_catch_rate": reviewer_catch_rate,
        "gates": gates,
        "ok": all(gates.values()),
    }


def judge_calibration_kappa(
    human_labels: Sequence[Any],
    judge_labels: Sequence[Any],
    *,
    threshold: float = 0.80,
    min_samples: int = 20,
    confidence: float = 0.95,
) -> dict[str, Any]:
    """Compute Cohen's kappa between human expert and LLM-judge labels (gate >= 0.80)."""
    if not 0.0 <= threshold <= 1.0:
        raise ValueError(f"Calibration threshold must be in [0, 1], got {threshold}.")
    stats_out = cohen_kappa(human_labels, judge_labels, confidence=confidence)
    kappa = float(stats_out["kappa"])
    ci = stats_out["kappa_ci95"]
    ci_list = [float(ci[0]), float(ci[1])] if isinstance(ci, (tuple, list)) else list(ci)
    n = int(stats_out["n"])

    calibrated = kappa >= threshold
    sample_size_sufficient = n >= min_samples

    # ADR-013 rule 4: also verify OVERREACH recall >= 0.90 when OVERREACH labels are present.
    overreach_human = [
        i for i, lbl in enumerate(human_labels) if str(lbl).strip().upper() == "OVERREACH"
    ]
    overreach_recall: float | None = None
    overreach_recall_ok: bool | None = None
    if overreach_human:
        caught = sum(
            1
            for i in overreach_human
            if str(judge_labels[i]).strip().upper() == "OVERREACH"
        )
        overreach_recall = caught / len(overreach_human)
        overreach_recall_ok = overreach_recall >= 0.90

    return {
        "kappa": kappa,
        "kappa_ci95": ci_list,
        "raw_agreement": float(stats_out["raw_agreement"]),
        "n": n,
        "categories": stats_out["categories"],
        "table": stats_out["table"],
        "threshold": float(threshold),
        "calibrated": calibrated,
        "min_samples": int(min_samples),
        "sample_size_sufficient": sample_size_sufficient,
        "overreach_recall": overreach_recall,
        "overreach_recall_ok": overreach_recall_ok,
        "hard_gate_ready": bool(
            calibrated
            and sample_size_sufficient
            and (overreach_recall_ok is not False)
        ),
    }


def _extract_metric_value(summary: Mapping[str, Any], canonical_name: str) -> float | None:
    aliases = _SUMMARY_KEY_ALIASES.get(canonical_name, (canonical_name,))
    for key in aliases:
        if key in summary and summary[key] is not None:
            raw = summary[key]
            if isinstance(raw, bool):
                raise ValueError(f"Metric {key!r} must be numeric, not boolean.")
            val = float(raw)
            if math.isnan(val) or math.isinf(val):
                raise ValueError(f"Metric {key!r} must be a finite number, got {raw!r}.")
            return val
    return None


def _compare_threshold(value: float, op: str, threshold: float) -> bool:
    if op == ">=":
        return value >= threshold
    if op == "<=":
        return value <= threshold
    if op == "<":
        return value < threshold
    if op == "==":
        return math.isclose(value, threshold, abs_tol=1e-12)
    raise ValueError(f"Unsupported comparison operator: {op!r}")


def evaluate_l3_gates(summary: Mapping[str, Any]) -> dict[str, Any]:
    """Evaluate a metric summary fail-closed against all locked ADR-013 L3 release gates.

    Required locked gates:
    - ``pass_hat_3 >= 0.90``
    - ``citation_precision >= 0.95``
    - ``citation_recall >= 0.90``
    - ``unsupported_claim_rate <= 0.02``
    - ``fabricated_doi_rate == 0.0``
    - ``mast_failure_rate < 0.05``
    - ``judge_kappa >= 0.80``

    Optional gates (evaluated when present in ``summary``):
    - ``reviewer_catch_rate >= 0.85``
    - ``race_rubric_score >= 0.85``
    - ``pass_at_3 >= 0.95``
    - ``semantic_adversarial_catch_rate >= 0.95``
    """
    checks: dict[str, dict[str, Any]] = {}
    failed_gates: list[str] = []

    for metric_name, rule in ADR013_L3_THRESHOLDS.items():
        val = _extract_metric_value(summary, metric_name)
        op = str(rule["op"])
        threshold = float(rule["threshold"])
        if val is None:
            checks[metric_name] = {
                "value": None,
                "op": op,
                "threshold": threshold,
                "required": True,
                "passed": False,
                "reason": "missing_required_metric",
            }
            failed_gates.append(metric_name)
        else:
            passed = _compare_threshold(val, op, threshold)
            checks[metric_name] = {
                "value": val,
                "op": op,
                "threshold": threshold,
                "required": True,
                "passed": passed,
                "reason": None if passed else f"{val} failed {op} {threshold}",
            }
            if not passed:
                failed_gates.append(metric_name)

    for metric_name, rule in ADR013_OPTIONAL_THRESHOLDS.items():
        val = _extract_metric_value(summary, metric_name)
        if val is None:
            continue
        op = str(rule["op"])
        threshold = float(rule["threshold"])
        passed = _compare_threshold(val, op, threshold)
        checks[metric_name] = {
            "value": val,
            "op": op,
            "threshold": threshold,
            "required": False,
            "passed": passed,
            "reason": None if passed else f"{val} failed {op} {threshold}",
        }
        if not passed:
            failed_gates.append(metric_name)

    all_passed = len(failed_gates) == 0
    return {
        "ok": all_passed,
        "exit_code": int(ExitCode.OK if all_passed else ExitCode.GATE_BLOCKED),
        "thresholds": {
            k: f"{v['op']} {v['threshold']}" for k, v in ADR013_L3_THRESHOLDS.items()
        },
        "checks": checks,
        "failed_gates": failed_gates,
        "passed_count": sum(1 for item in checks.values() if item["passed"]),
        "total_count": len(checks),
    }
