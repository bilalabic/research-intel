"""Optional lazy Prefect 3.0 wrapper for headless batch pipelines (ADR-001 Phase 3).

CRITICAL: ``prefect`` is NEVER imported at module load time so core ``research-intel``
stays lightweight, 100% Python 3.14-safe, and free of mandatory orchestration frameworks.
Install optional Prefect support only when scheduling headless CI/batch flows via
``uv sync --extra batch``.
"""

from __future__ import annotations

import importlib
import importlib.util
import sys
from pathlib import Path
from typing import Any

from research_intel.batch.runner import run_batch
from research_intel.batch.spec import BatchRunState, BatchSpec, load_batch_spec
from research_intel.core.workspace import Workspace


class OptionalBatchDependencyError(ImportError):
    """Raised when optional ``prefect`` dependency (``--extra batch``) is unavailable."""

    def __init__(
        self,
        package: str = "prefect",
        *,
        extra: str = "batch",
        remediation: str | None = None,
    ) -> None:
        self.package = package
        self.extra = extra
        self.remediation = remediation or (
            f"Install optional Prefect 3.0 batch support with `uv sync --extra {extra}`."
        )
        super().__init__(
            f"Optional dependency {package!r} is not installed. {self.remediation}"
        )


def is_prefect_available() -> bool:
    """Return True if ``prefect`` is importable without eagerly importing it."""
    if "prefect" in sys.modules:
        return sys.modules["prefect"] is not None
    try:
        return importlib.util.find_spec("prefect") is not None
    except (ImportError, ValueError):
        return False


def build_prefect_flow(
    spec: BatchSpec | Path | str,
    workspace_root: Path | str,
    *,
    flow_name: str | None = None,
) -> Any:
    """Build a Prefect 3.0 ``@flow`` wrapping deterministic Layer 1 ``run_batch``.

    Raises ``OptionalBatchDependencyError`` with ``uv sync --extra batch`` remediation
    whenever ``prefect`` is not installed.
    """
    spec_obj = spec if isinstance(spec, BatchSpec) else load_batch_spec(spec)

    if not is_prefect_available():
        raise OptionalBatchDependencyError("prefect", extra="batch")

    try:
        prefect_mod = importlib.import_module("prefect")
    except ImportError as exc:
        raise OptionalBatchDependencyError("prefect", extra="batch") from exc

    flow_decorator = getattr(prefect_mod, "flow", None)
    if not callable(flow_decorator):
        raise OptionalBatchDependencyError(
            "prefect",
            extra="batch",
            remediation=(
                "Installed 'prefect' package does not expose '@flow'; "
                "reinstall with `uv sync --extra batch`."
            ),
        )

    resolved_root = Path(workspace_root).resolve()
    resolved_name = flow_name or f"research-intel-{spec_obj.batch_name}"

    @flow_decorator(name=resolved_name)
    def _research_intel_batch_flow(
        *,
        run_id: str | None = None,
        resume: bool = False,
        fail_fast: bool | None = None,
    ) -> BatchRunState:
        ws = Workspace.open(resolved_root)
        return run_batch(
            ws,
            spec_obj,
            run_id=run_id,
            resume=resume,
            fail_fast=fail_fast,
        )

    return _research_intel_batch_flow


__all__ = [
    "OptionalBatchDependencyError",
    "build_prefect_flow",
    "is_prefect_available",
]
