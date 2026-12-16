"""Optional headless Layer 1 batch pipeline runner and lazy Prefect 3.0 wrapper (ADR-001)."""

from __future__ import annotations

from research_intel.batch.prefect_flow import (
    OptionalBatchDependencyError,
    build_prefect_flow,
    is_prefect_available,
)
from research_intel.batch.runner import (
    BatchRunnerError,
    BatchRunNotFoundError,
    BatchSpecDriftError,
    InvalidRunIdError,
    batch_runs_dir,
    checkpoint_path_for,
    generate_run_id,
    list_batch_runs,
    load_batch_run,
    run_batch,
    validate_run_id,
)
from research_intel.batch.spec import (
    RUN_ID_PATTERN,
    STEP_ID_PATTERN,
    VALID_BATCH_STEP_KINDS,
    BatchRunState,
    BatchRunStatus,
    BatchSpec,
    BatchStepKind,
    BatchStepSpec,
    StepCheckpoint,
    StepStatus,
    compute_spec_sha256,
    load_batch_spec,
)

__all__ = [
    "BatchRunNotFoundError",
    "BatchRunState",
    "BatchRunStatus",
    "BatchRunnerError",
    "BatchSpec",
    "BatchSpecDriftError",
    "BatchStepKind",
    "BatchStepSpec",
    "InvalidRunIdError",
    "OptionalBatchDependencyError",
    "RUN_ID_PATTERN",
    "STEP_ID_PATTERN",
    "StepCheckpoint",
    "StepStatus",
    "VALID_BATCH_STEP_KINDS",
    "batch_runs_dir",
    "build_prefect_flow",
    "checkpoint_path_for",
    "compute_spec_sha256",
    "generate_run_id",
    "is_prefect_available",
    "list_batch_runs",
    "load_batch_run",
    "load_batch_spec",
    "run_batch",
    "validate_run_id",
]
