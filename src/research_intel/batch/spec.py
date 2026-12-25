"""Declarative Layer 1 headless batch pipeline specification and checkpoint models (v2.0).

Implements the ADR-001 Phase 3 headless batch contract:
- Every allowed ``BatchStepKind`` is a 100% deterministic Layer 1 kernel operation
  with ZERO LLM API calls (preserving the interactive double-orchestration ban).
- ``BatchSpec`` loads from YAML or JSON with strict Pydantic v2 validation and
  canonical SHA-256 fingerprinting for fail-closed ``--resume`` drift detection.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from research_intel.core.io_utils import read_text_utf8, safe_load_yaml, sha256_bytes
from research_intel.schemas.common import (
    SCHEMA_VERSION,
    CapabilityGateId,
    ExitCode,
    IsoDatetime,
    Sha256Hex,
    utc_now_iso,
)

BatchStepKind = Literal[
    "verify_catalog",
    "rebuild_index",
    "check_gates",
    "check_privacy",
    "mast_scan",
    "export_disclosure",
    "export_bib",
]

VALID_BATCH_STEP_KINDS: tuple[str, ...] = (
    "verify_catalog",
    "rebuild_index",
    "check_gates",
    "check_privacy",
    "mast_scan",
    "export_disclosure",
    "export_bib",
)

StepStatus = Literal["pending", "passed", "failed", "skipped"]
BatchRunStatus = Literal["pending", "running", "passed", "failed"]

STEP_ID_PATTERN = r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$"
RUN_ID_PATTERN = r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$"
MAX_BATCH_SPEC_BYTES = 2 * 1024 * 1024

_VALID_PRIVACY_SCOPES: frozenset[str] = frozenset({"provenance", "outputs", "cache"})
_VALID_DISCLOSURE_FORMATS: frozenset[str] = frozenset(
    {"tubitak-uyz", "ieee", "elsevier", "generic"}
)
_VALID_GATE_IDS: frozenset[str] = frozenset(g.value for g in CapabilityGateId)
_SAFE_ID_RE = re.compile(STEP_ID_PATTERN)


def _check_bool_param(params: dict[str, Any], key: str, step_id: str) -> None:
    if key in params and not isinstance(params[key], bool):
        raise ValueError(f"Step '{step_id}' param '{key}' must be a boolean.")


def _check_optional_str_param(params: dict[str, Any], key: str, step_id: str) -> None:
    if key in params and params[key] is not None:
        if not isinstance(params[key], str) or not params[key].strip():
            raise ValueError(f"Step '{step_id}' param '{key}' must be a non-empty string or null.")


class BatchStepSpec(BaseModel):
    """Single deterministic Layer 1 step inside a headless ``BatchSpec``."""

    model_config = ConfigDict(extra="forbid")

    step_id: str = Field(..., min_length=1, max_length=64, pattern=STEP_ID_PATTERN)
    kind: BatchStepKind
    params: dict[str, Any] = Field(default_factory=dict)
    required: bool = True

    @model_validator(mode="after")
    def _validate_step_params(self) -> BatchStepSpec:
        if ".." in self.step_id:
            raise ValueError(f"Step step_id must not contain '..': {self.step_id!r}")

        params = self.params
        if self.kind == "verify_catalog":
            for key in ("strict", "recheck", "offline"):
                _check_bool_param(params, key, self.step_id)
        elif self.kind == "check_gates":
            for key in ("strict", "persist"):
                _check_bool_param(params, key, self.step_id)
            _check_optional_str_param(params, "stage", self.step_id)
            if "gates" in params and params["gates"] is not None:
                raw_gates = params["gates"]
                if not isinstance(raw_gates, list) or not all(
                    isinstance(g, str) and g in _VALID_GATE_IDS for g in raw_gates
                ):
                    raise ValueError(
                        f"Step '{self.step_id}' param 'gates' must be a list of valid "
                        f"CapabilityGateId values: {sorted(_VALID_GATE_IDS)}."
                    )
        elif self.kind == "check_privacy":
            if "scopes" in params and params["scopes"] is not None:
                raw_scopes = params["scopes"]
                if not isinstance(raw_scopes, list) or not all(
                    isinstance(s, str) and s in _VALID_PRIVACY_SCOPES for s in raw_scopes
                ):
                    raise ValueError(
                        f"Step '{self.step_id}' param 'scopes' must be a list of valid "
                        f"privacy scopes: {sorted(_VALID_PRIVACY_SCOPES)}."
                    )
        elif self.kind == "mast_scan":
            _check_optional_str_param(params, "traces_dir", self.step_id)
            if "max_failure_rate" in params:
                val = params["max_failure_rate"]
                if (
                    isinstance(val, bool)
                    or not isinstance(val, (int, float))
                    or not (0.0 < val <= 1.0)
                ):
                    raise ValueError(
                        f"Step '{self.step_id}' param 'max_failure_rate' must be in (0, 1]."
                    )
            for key in ("max_concurrent_workers", "repetition_threshold"):
                if key in params:
                    val = params[key]
                    if isinstance(val, bool) or not isinstance(val, int) or val < 1:
                        raise ValueError(
                            f"Step '{self.step_id}' param '{key}' must be an integer >= 1."
                        )
        elif self.kind == "export_disclosure":
            if "format" in params and params["format"] is not None:
                fmt = params["format"]
                if not isinstance(fmt, str) or fmt not in _VALID_DISCLOSURE_FORMATS:
                    raise ValueError(
                        f"Step '{self.step_id}' param 'format' must be one of "
                        f"{sorted(_VALID_DISCLOSURE_FORMATS)}."
                    )
            _check_optional_str_param(params, "out", self.step_id)
        elif self.kind == "export_bib":
            _check_bool_param(params, "include_blocked", self.step_id)
            _check_optional_str_param(params, "out", self.step_id)

        return self


class BatchSpec(BaseModel):
    """Declarative headless batch pipeline specification (schema v2.0.0)."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["2.0.0"] = SCHEMA_VERSION
    batch_name: str = Field(..., min_length=1, max_length=128)
    workspace_path: str | None = None
    fail_fast: bool = True
    steps: list[BatchStepSpec] = Field(..., min_length=1)

    @model_validator(mode="after")
    def _validate_spec_invariants(self) -> BatchSpec:
        cleaned_name = self.batch_name.strip()
        if not cleaned_name:
            raise ValueError("batch_name must not be empty or whitespace-only.")
        self.batch_name = cleaned_name

        if self.workspace_path is not None and not self.workspace_path.strip():
            raise ValueError("workspace_path must be null or a non-empty path string.")

        seen: set[str] = set()
        for step in self.steps:
            if step.step_id in seen:
                raise ValueError(f"Duplicate step_id in BatchSpec: {step.step_id!r}")
            seen.add(step.step_id)
        return self


class StepCheckpoint(BaseModel):
    """Persistent execution checkpoint for one batch pipeline step."""

    model_config = ConfigDict(extra="forbid")

    step_id: str = Field(..., min_length=1, max_length=64, pattern=STEP_ID_PATTERN)
    kind: BatchStepKind
    status: StepStatus = "pending"
    exit_code: int | None = None
    duration_ms: float = Field(default=0.0, ge=0.0)
    summary: dict[str, Any] = Field(default_factory=dict)
    error: str | None = None
    required: bool = True


class BatchRunState(BaseModel):
    """Persistent checkpoint state stored at ``.research/batch-runs/<run_id>.json``."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["2.0.0"] = SCHEMA_VERSION
    run_id: str = Field(..., min_length=1, max_length=64, pattern=RUN_ID_PATTERN)
    batch_name: str = Field(..., min_length=1, max_length=128)
    spec_sha256: Sha256Hex
    workspace_fingerprint_sha256: Sha256Hex | None = None
    status: BatchRunStatus = "pending"
    started_at: IsoDatetime = Field(default_factory=utc_now_iso)
    finished_at: IsoDatetime | None = None
    steps: list[StepCheckpoint] = Field(default_factory=list)
    exit_code: int = int(ExitCode.OK)
    fail_fast: bool = True
    resumed: bool = False
    resumed_step_ids: list[str] = Field(default_factory=list)
    provenance_event_id: str | None = None
    checkpoint_path: str | None = None


def compute_spec_sha256(spec: BatchSpec) -> str:
    """Compute canonical SHA-256 fingerprint of a validated ``BatchSpec``."""
    canonical = json.dumps(
        spec.model_dump(mode="json"),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return sha256_bytes(canonical.encode("utf-8"))


def load_batch_spec(path: Path | str) -> BatchSpec:
    """Load and validate a ``BatchSpec`` from a UTF-8 YAML or JSON file."""
    spec_path = Path(path)
    if not spec_path.is_file():
        raise FileNotFoundError(f"Batch spec file not found: {spec_path}")

    size_bytes = spec_path.stat().st_size
    if size_bytes > MAX_BATCH_SPEC_BYTES:
        raise ValueError(
            f"Batch spec file exceeds maximum allowed size of {MAX_BATCH_SPEC_BYTES} bytes "
            f"(got {size_bytes} bytes): {spec_path}"
        )

    raw_text = read_text_utf8(spec_path).strip()
    if not raw_text:
        raise ValueError(f"Batch spec file is empty: {spec_path}")

    suffix = spec_path.suffix.lower()
    if suffix == ".json":
        try:
            payload = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid JSON in batch spec {spec_path}: {exc}") from exc
    elif suffix in {".yaml", ".yml"}:
        try:
            payload = safe_load_yaml(raw_text, max_bytes=MAX_BATCH_SPEC_BYTES)
        except yaml.YAMLError as exc:
            raise ValueError(f"Invalid YAML in batch spec {spec_path}: {exc}") from exc
    else:
        try:
            payload = json.loads(raw_text)
        except json.JSONDecodeError:
            try:
                payload = safe_load_yaml(raw_text, max_bytes=MAX_BATCH_SPEC_BYTES)
            except yaml.YAMLError as exc:
                raise ValueError(
                    f"Batch spec {spec_path} could not be parsed as JSON or YAML: {exc}"
                ) from exc

    if not isinstance(payload, dict):
        raise ValueError(
            f"Batch spec root in {spec_path} must be a YAML/JSON object "
            f"(got {type(payload).__name__})."
        )

    return BatchSpec.model_validate(payload)


__all__ = [
    "BatchRunState",
    "BatchRunStatus",
    "BatchSpec",
    "BatchStepKind",
    "BatchStepSpec",
    "MAX_BATCH_SPEC_BYTES",
    "RUN_ID_PATTERN",
    "STEP_ID_PATTERN",
    "StepCheckpoint",
    "StepStatus",
    "VALID_BATCH_STEP_KINDS",
    "compute_spec_sha256",
    "load_batch_spec",
]
