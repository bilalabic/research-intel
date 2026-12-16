"""Phase 2B Evaluation Harness, MAST Trace Health Scanner, and 3-Host Parity (ADR-013)."""

from __future__ import annotations

from research_intel.evals.inspect_tasks import (
    OptionalDependencyMissingError,
    build_inspect_task,
    default_adversarial_l2_path,
    default_golden_tasks_path,
    get_task_spec,
    is_inspect_ai_available,
    list_eval_tasks,
    score_trajectory_offline,
)
from research_intel.evals.mast_scanner import (
    DEFAULT_MAX_CONCURRENT_WORKERS,
    DEFAULT_MAX_FAILURE_RATE,
    DEFAULT_REPETITION_THRESHOLD,
    MastFinding,
    scan_mast_health,
)
from research_intel.evals.metrics import (
    ADR013_L3_THRESHOLDS,
    ADR013_OPTIONAL_THRESHOLDS,
    citation_metrics,
    evaluate_l3_gates,
    judge_calibration_kappa,
    pass_at_k,
    pass_hat_k,
)
from research_intel.evals.parity import (
    DEFAULT_MAX_SCORE_SPREAD,
    HOST_DISPLAY_NAMES,
    REQUIRED_HOSTS,
    normalize_host_name,
    score_three_host_parity,
)

__all__ = [
    "ADR013_L3_THRESHOLDS",
    "ADR013_OPTIONAL_THRESHOLDS",
    "DEFAULT_MAX_CONCURRENT_WORKERS",
    "DEFAULT_MAX_FAILURE_RATE",
    "DEFAULT_MAX_SCORE_SPREAD",
    "DEFAULT_REPETITION_THRESHOLD",
    "HOST_DISPLAY_NAMES",
    "MastFinding",
    "OptionalDependencyMissingError",
    "REQUIRED_HOSTS",
    "build_inspect_task",
    "citation_metrics",
    "default_adversarial_l2_path",
    "default_golden_tasks_path",
    "evaluate_l3_gates",
    "get_task_spec",
    "is_inspect_ai_available",
    "judge_calibration_kappa",
    "list_eval_tasks",
    "normalize_host_name",
    "pass_at_k",
    "pass_hat_k",
    "scan_mast_health",
    "score_three_host_parity",
    "score_trajectory_offline",
]
