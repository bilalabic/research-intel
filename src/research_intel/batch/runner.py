"""Resumable headless Layer 1 batch pipeline runner (ADR-001 Phase 3).

Executes declarative ``BatchSpec`` steps strictly against existing deterministic
Layer 1 core modules (ZERO LLM API calls), persisting atomic step checkpoints under
git-ignored ``.research/batch-runs/<run_id>.json`` and recording a privacy-scrubbed
``ProvenanceEvent`` in ``logs/provenance.jsonl``.
"""

from __future__ import annotations

import json
import re
import secrets
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from research_intel.audit.capability_gates import evaluate_gates
from research_intel.audit.privacy import scan_workspace_privacy
from research_intel.batch.spec import (
    RUN_ID_PATTERN,
    BatchRunState,
    BatchSpec,
    BatchStepSpec,
    StepCheckpoint,
    compute_spec_sha256,
)
from research_intel.core.io_utils import (
    read_json,
    read_jsonl,
    sha256_bytes,
    sha256_file,
    write_json,
    write_text_utf8,
)
from research_intel.core.provenance import (
    export_ai_disclosure,
    generate_prov_id,
    record_event,
)
from research_intel.core.security import redact_secrets, resolve_safe_path
from research_intel.core.workspace import Workspace
from research_intel.evals.mast_scanner import (
    DEFAULT_MAX_CONCURRENT_WORKERS,
    DEFAULT_MAX_FAILURE_RATE,
    DEFAULT_REPETITION_THRESHOLD,
    scan_mast_health,
)
from research_intel.export.bib_csl import export_bibtex
from research_intel.index.sqlite_fts import rebuild_index
from research_intel.schemas.common import ExitCode, utc_now_iso
from research_intel.schemas.pack import DisclosureFormat
from research_intel.verify.service import verify_catalog

_RUN_ID_RE = re.compile(RUN_ID_PATTERN)
_EMAIL_SCRUB_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_WINDOWS_DRIVE_PREFIX_RE = re.compile(r"^[A-Za-z]:")
_WINDOWS_RESERVED_DEVICE_NAMES: frozenset[str] = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)
_PROTECTED_TOP_LEVEL_NAMES: frozenset[str] = frozenset(
    {
        "workspace.json",
        "agents.md",
        "claude.md",
        ".gitignore",
        ".gitattributes",
        ".git",
        ".research",
        "state",
        "knowledge",
        "logs",
        "data",
        "analysis",
    }
)
_VERIFICATION_GATE_STEP_KINDS: frozenset[str] = frozenset(
    {"verify_catalog", "check_gates", "check_privacy", "mast_scan"}
)


class BatchRunnerError(Exception):
    """Structured error raised for headless batch usage/resume contract violations."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "BATCH_ERROR",
        exit_code: ExitCode = ExitCode.USAGE_ERROR,
        remediation: str | None = None,
    ) -> None:
        self.code = code
        self.exit_code = exit_code
        self.remediation = remediation
        super().__init__(message)


class InvalidRunIdError(BatchRunnerError, ValueError):
    """Raised when ``run_id`` is malformed or attempts path traversal."""

    def __init__(self, message: str, *, remediation: str | None = None) -> None:
        super().__init__(
            message,
            code="INVALID_RUN_ID",
            exit_code=ExitCode.USAGE_ERROR,
            remediation=remediation
            or "Use a safe alphanumeric/kebab run_id matching ^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$.",
        )


class BatchRunNotFoundError(BatchRunnerError, FileNotFoundError):
    """Raised when a requested batch checkpoint does not exist."""

    def __init__(self, message: str, *, remediation: str | None = None) -> None:
        super().__init__(
            message,
            code="BATCH_RUN_NOT_FOUND",
            exit_code=ExitCode.USAGE_ERROR,
            remediation=remediation
            or "Run 'ri batch status' to inspect available run IDs, or omit --resume.",
        )


class BatchSpecDriftError(BatchRunnerError):
    """Fail-closed error raised when ``--resume`` detects a modified ``spec_sha256``."""

    def __init__(self, message: str, *, remediation: str | None = None) -> None:
        super().__init__(
            message,
            code="BATCH_SPEC_DRIFT",
            exit_code=ExitCode.USAGE_ERROR,
            remediation=remediation
            or (
                "Restore the original batch spec file to resume this run, "
                "or start a fresh run without --resume."
            ),
        )


def batch_runs_dir(ws: Workspace) -> Path:
    """Return the git-ignored directory storing batch run checkpoints."""
    return ws.research_dir / "batch-runs"


def validate_run_id(run_id: str) -> str:
    """Validate ``run_id`` strictly to prevent path traversal or reserved Windows filenames."""
    cleaned = str(run_id).strip()
    if not cleaned or ".." in cleaned or not _RUN_ID_RE.match(cleaned):
        raise InvalidRunIdError(f"Invalid batch run_id: {run_id!r}")
    if cleaned.endswith((".", " ")):
        raise InvalidRunIdError(f"Batch run_id must not end with a dot or space: {run_id!r}")
    stem = cleaned.split(".", 1)[0].upper()
    if stem in _WINDOWS_RESERVED_DEVICE_NAMES:
        raise InvalidRunIdError(f"Batch run_id uses reserved Windows device name: {run_id!r}")
    return cleaned


def _resolve_batch_output_path(
    ws: Workspace,
    out_raw: str | Path,
    *,
    allow_library_bib: bool = False,
) -> Path:
    """Resolve a batch export path strictly inside ``outputs/`` (or ``sources/library.bib``)."""
    raw = str(out_raw).strip()
    if not raw:
        raise ValueError("Batch export output path must not be empty.")
    if "\x00" in raw or raw.startswith(("\\\\", "//")):
        raise ValueError(f"Unsafe or network batch export path rejected: {raw!r}")

    # Resolve via ws.safe_path first so escaping paths report consistent 'escapes root' errors
    candidate = ws.safe_path(raw)
    ws_resolved = ws.root.resolve()

    raw_obj = Path(raw)
    if (
        raw_obj.is_absolute()
        or bool(raw_obj.anchor)
        or _WINDOWS_DRIVE_PREFIX_RE.match(raw) is not None
        or raw.startswith(("/", "\\"))
    ):
        raise ValueError(f"Batch export path must be relative inside outputs/: {raw!r}")

    raw_segments = [seg for seg in raw.replace("\\", "/").split("/") if seg]
    rel_parts = candidate.relative_to(ws_resolved).parts
    if not rel_parts:
        raise ValueError("Batch export path must not target the workspace root directory.")

    for seg in (*raw_segments, *rel_parts):
        if ":" in seg:
            raise ValueError(f"NTFS alternate data stream path rejected: {raw!r}")
        if seg.endswith((".", " ")) or seg != seg.rstrip(" ."):
            raise ValueError(f"Trailing dot or whitespace in export path rejected: {raw!r}")
        if seg.split(".", 1)[0].upper() in _WINDOWS_RESERVED_DEVICE_NAMES:
            raise ValueError(f"Reserved Windows device name in export path rejected: {raw!r}")

    if rel_parts[0].lower() in _PROTECTED_TOP_LEVEL_NAMES:
        raise ValueError(
            f"Batch export cannot overwrite protected workspace path under {rel_parts[0]!r}."
        )

    outputs_resolved = ws.outputs_dir.resolve()
    in_outputs = candidate.is_relative_to(outputs_resolved) and candidate != outputs_resolved
    is_allowed_bib = allow_library_bib and candidate == ws.library_bib_path.resolve()
    if not (in_outputs or is_allowed_bib):
        raise ValueError(
            "Batch export path must reside strictly inside outputs/ "
            "(or sources/library.bib for export_bib)."
        )
    return candidate


def compute_workspace_fingerprint(ws: Workspace) -> str:
    """Compute a deterministic SHA-256 fingerprint over canonical workspace data & outputs."""
    canonical_files: dict[str, str | None] = {}
    for label, path in (
        ("workspace.json", ws.config_path),
        ("sources/catalog.json", ws.catalog_path),
        ("knowledge/evidence.jsonl", ws.evidence_path),
        ("knowledge/claims.jsonl", ws.claims_path),
    ):
        if path.is_file() and not path.is_symlink():
            canonical_files[label] = sha256_file(path)
        else:
            canonical_files[label] = None

    outputs_hashes: dict[str, str] = {}
    if ws.outputs_dir.is_dir():
        for file_path in sorted(ws.outputs_dir.rglob("*")):
            if file_path.is_symlink() or not file_path.is_file():
                continue
            rel = file_path.relative_to(ws.outputs_dir).as_posix()
            outputs_hashes[rel] = sha256_file(file_path)

    traces_hashes: dict[str, str] = {}
    if ws.traces_dir.is_dir():
        for trace_path in sorted(ws.traces_dir.glob("*.jsonl")):
            if trace_path.is_symlink() or not trace_path.is_file():
                continue
            traces_hashes[trace_path.name] = sha256_file(trace_path)

    payload = json.dumps(
        {
            "canonical": canonical_files,
            "outputs": outputs_hashes,
            "traces": traces_hashes,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return sha256_bytes(payload)


def _is_checkpoint_provenance_valid(
    ws: Workspace,
    stored: BatchRunState,
    cp_path: Path,
) -> bool:
    """Verify checkpoint file SHA-256 matches its recorded ``logs/provenance.jsonl`` entry."""
    if cp_path.is_symlink() or not cp_path.is_file():
        return False
    if not stored.provenance_event_id or not ws.provenance_path.is_file():
        return False
    try:
        actual_sha = sha256_file(cp_path)
        events = read_jsonl(ws.provenance_path)
    except (OSError, ValueError):
        return False
    for row in reversed(events):
        if row.get("prov_id") == stored.provenance_event_id:
            return row.get("output_sha256") == actual_sha
    return False


def generate_run_id() -> str:
    """Generate a unique, filesystem-safe batch run identifier."""
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    token = secrets.token_hex(4)
    return f"batch-{stamp}-{token}"


def checkpoint_path_for(ws: Workspace, run_id: str) -> Path:
    """Resolve ``.research/batch-runs/<run_id>.json`` safely inside the workspace."""
    safe_id = validate_run_id(run_id)
    runs_dir = batch_runs_dir(ws)
    return resolve_safe_path(runs_dir, f"{safe_id}.json")


def _save_checkpoint(ws: Workspace, state: BatchRunState) -> Path:
    path = checkpoint_path_for(ws, state.run_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    return write_json(path, state, atomic=True)


def load_batch_run(ws: Workspace, run_id: str) -> BatchRunState:
    """Load and validate a persisted ``BatchRunState`` checkpoint by ``run_id``."""
    path = checkpoint_path_for(ws, run_id)
    if path.is_symlink():
        raise BatchRunnerError(
            f"Symlink batch checkpoint is forbidden: {run_id!r}",
            code="SYMLINK_CHECKPOINT_REJECTED",
            exit_code=ExitCode.USAGE_ERROR,
        )
    if not path.is_file():
        raise BatchRunNotFoundError(
            f"Batch run checkpoint '{run_id}' not found at {path}."
        )
    return BatchRunState.model_validate(read_json(path))


def list_batch_runs(ws: Workspace) -> list[BatchRunState]:
    """List persisted ``BatchRunState`` checkpoints sorted newest-first."""
    runs_dir = batch_runs_dir(ws)
    if not runs_dir.is_dir():
        return []

    runs: list[BatchRunState] = []
    for path in sorted(runs_dir.glob("*.json")):
        if path.name.startswith(".ri_tmp_") or path.is_symlink():
            continue
        try:
            runs.append(BatchRunState.model_validate(read_json(path)))
        except (ValueError, OSError):
            continue

    runs.sort(key=lambda r: (r.started_at, r.run_id), reverse=True)
    return runs


def _scrub_note(text: str) -> str:
    cleaned = redact_secrets(text)
    cleaned = _EMAIL_SCRUB_RE.sub("[REDACTED_EMAIL]", cleaned)
    return cleaned[:480]


def _execute_step(
    ws: Workspace,
    step: BatchStepSpec,
) -> tuple[bool, ExitCode, dict[str, Any], str | None]:
    """Execute one deterministic Layer 1 step against existing core modules."""
    params = step.params

    if step.kind == "verify_catalog":
        strict = bool(params.get("strict", False))
        recheck = bool(params.get("recheck", False))
        offline = bool(params.get("offline", not recheck))
        res = verify_catalog(ws, strict=strict, recheck=recheck, offline=offline)
        summary: dict[str, Any] = {
            "total_sources": res.total_sources,
            "tier_counts": dict(res.tier_counts),
            "blocked_source_ids": list(res.blocked_source_ids),
            "retracted_source_ids": list(res.retracted_source_ids),
            "unverified_source_ids": list(res.unverified_source_ids),
            "transient_error_source_ids": list(res.transient_error_source_ids),
            "strict_violation_source_ids": list(res.strict_violation_source_ids),
            "gate_status": res.gate_status.value,
            "provenance_event_id": res.provenance_event_id,
        }
        err_msg = (
            redact_secrets("; ".join(e.message for e in res.errors))
            if not res.ok and res.errors
            else (None if res.ok else "Catalog verification failed.")
        )
        return bool(res.ok), res.exit_code, summary, err_msg

    if step.kind == "rebuild_index":
        stats = rebuild_index(ws)
        return True, ExitCode.OK, stats.model_dump(mode="json"), None

    if step.kind == "check_gates":
        gates = params.get("gates")
        stage = params.get("stage")
        strict = bool(params.get("strict", False))
        persist = bool(params.get("persist", True))
        rep = evaluate_gates(
            ws,
            gates=gates,
            stage=stage,
            strict=strict,
            persist=persist,
        )
        summary = {
            "evaluated_gates": list(rep["evaluated_gates"]),
            "capability_gates": dict(rep["capability_gates"]),
            "counters": dict(rep["counters"]),
            "errors_count": len(rep["errors"]),
            "warnings_count": len(rep["warnings"]),
        }
        ok = bool(rep["ok"])
        exit_code = ExitCode(int(rep["exit_code"]))
        err_msg = (
            redact_secrets(
                "; ".join(
                    f"{e.get('gate', 'GATE')}:{e.get('code', 'ERR')}: {e.get('message', '')}"
                    for e in rep["errors"]
                )
            )
            if not ok and rep["errors"]
            else (None if ok else "Capability gate check failed.")
        )
        return ok, exit_code, summary, err_msg

    if step.kind == "check_privacy":
        scopes = params.get("scopes")
        rep = scan_workspace_privacy(ws, scopes=scopes)
        ok = bool(rep["ok"])
        summary = {
            "ok": ok,
            "scanned_files": int(rep["scanned_files"]),
            "errors_count": len(rep["errors"]),
            "warnings_count": len(rep["warnings"]),
            "scopes": dict(rep["scopes"]),
        }
        exit_code = ExitCode.OK if ok else ExitCode.GATE_BLOCKED
        err_msg = (
            redact_secrets(
                "; ".join(
                    f"{f.get('scope', 'privacy')}:{f.get('code', 'ERR')}: {f.get('message', '')}"
                    for f in rep["errors"]
                )
            )
            if not ok and rep["errors"]
            else (None if ok else "Workspace privacy scan detected violations.")
        )
        return ok, exit_code, summary, err_msg

    if step.kind == "mast_scan":
        traces_dir_raw = params.get("traces_dir")
        resolved_traces_dir: Path | None = None
        if traces_dir_raw is not None:
            resolved_traces_dir = ws.safe_path(traces_dir_raw)
        max_failure_rate = float(params.get("max_failure_rate", DEFAULT_MAX_FAILURE_RATE))
        max_workers = int(params.get("max_concurrent_workers", DEFAULT_MAX_CONCURRENT_WORKERS))
        rep_threshold = int(params.get("repetition_threshold", DEFAULT_REPETITION_THRESHOLD))
        rep = scan_mast_health(
            ws,
            traces_dir=resolved_traces_dir,
            max_failure_rate=max_failure_rate,
            max_concurrent_workers=max_workers,
            repetition_threshold=rep_threshold,
        )
        ok = bool(rep["ok"])
        exit_code = ExitCode(int(rep["exit_code"]))
        summary = {
            "ok": ok,
            "mast_failure_rate": float(rep["mast_failure_rate"]),
            "threshold": float(rep["threshold"]),
            "total_trials": int(rep["total_trials"]),
            "failed_trials": int(rep["failed_trials"]),
            "has_critical_fm3": bool(rep["has_critical_fm3"]),
            "counts_by_category": dict(rep["counts_by_category"]),
            "findings_count": len(rep["findings"]),
        }
        err_msg = (
            redact_secrets(
                "; ".join(
                    f"{f.get('category', 'MAST')}:{f.get('code', 'ERR')}: {f.get('message', '')}"
                    for f in rep["findings"]
                )
            )
            if not ok and rep["findings"]
            else (None if ok else "MAST trajectory health check failed.")
        )
        return ok, exit_code, summary, err_msg

    if step.kind == "export_disclosure":
        cfg = ws.load_config()
        default_fmt: DisclosureFormat = (
            "tubitak-uyz" if cfg.active_pack.pack_id == "tubitak-2209a" else "generic"
        )
        fmt: DisclosureFormat = params.get("format") or default_fmt
        text = export_ai_disclosure(ws, fmt=fmt)
        out_raw = params.get("out")
        out_path = (
            _resolve_batch_output_path(ws, out_raw, allow_library_bib=False)
            if out_raw is not None
            else (ws.outputs_dir / f"ai-disclosure-{fmt}.md")
        )
        write_text_utf8(out_path, text, atomic=True)
        digest = sha256_file(out_path)
        summary = {
            "format": fmt,
            "output_path": str(out_path),
            "bytes_written": len(text.encode("utf-8")),
            "sha256": digest,
        }
        return True, ExitCode.OK, summary, None

    if step.kind == "export_bib":
        include_blocked = bool(params.get("include_blocked", False))
        catalog = ws.load_catalog()
        content = export_bibtex(catalog, include_blocked=include_blocked)
        out_raw = params.get("out")
        out_path = (
            _resolve_batch_output_path(ws, out_raw, allow_library_bib=True)
            if out_raw is not None
            else ws.library_bib_path
        )
        write_text_utf8(out_path, content, atomic=True)
        digest = sha256_file(out_path)
        entries_count = content.count("\n@") + (1 if content.lstrip().startswith("@") else 0)
        summary = {
            "output_path": str(out_path),
            "entries_count": entries_count,
            "include_blocked": include_blocked,
            "sha256": digest,
        }
        return True, ExitCode.OK, summary, None

    raise ValueError(f"Unsupported batch step kind: {step.kind!r}")


def _resolve_resume_target(ws: Workspace, spec: BatchSpec, run_id: str | None) -> BatchRunState:
    if run_id is not None:
        return load_batch_run(ws, run_id)

    existing = list_batch_runs(ws)
    if not existing:
        raise BatchRunNotFoundError(
            "No previous batch run checkpoint found to resume; pass --run-id or omit --resume."
        )
    for candidate in existing:
        if candidate.batch_name == spec.batch_name:
            return candidate
    return existing[0]


def run_batch(
    ws: Workspace,
    spec: BatchSpec,
    *,
    run_id: str | None = None,
    resume: bool = False,
    fail_fast: bool | None = None,
) -> BatchRunState:
    """Run (or resume) a declarative Layer 1 headless batch pipeline with atomic checkpoints."""
    effective_fail_fast = spec.fail_fast if fail_fast is None else bool(fail_fast)
    spec_sha = compute_spec_sha256(spec)

    if resume:
        stored = _resolve_resume_target(ws, spec, run_id)
        if stored.spec_sha256 != spec_sha:
            raise BatchSpecDriftError(
                f"Cannot resume batch run '{stored.run_id}': spec SHA-256 mismatch "
                f"(checkpoint={stored.spec_sha256[:12]}..., current={spec_sha[:12]}...)."
            )

        stored_cp_path = checkpoint_path_for(ws, stored.run_id)
        current_fingerprint = compute_workspace_fingerprint(ws)
        provenance_verified = _is_checkpoint_provenance_valid(ws, stored, stored_cp_path)
        workspace_unchanged = (
            stored.workspace_fingerprint_sha256 is not None
            and stored.workspace_fingerprint_sha256 == current_fingerprint
        )

        stored_by_id = {cp.step_id: cp for cp in stored.steps}
        merged_steps: list[StepCheckpoint] = []
        for step_spec in spec.steps:
            prev = stored_by_id.get(step_spec.step_id)
            step_consistent = (
                prev is not None
                and prev.status == "passed"
                and prev.exit_code == int(ExitCode.OK)
                and prev.error is None
                and prev.kind == step_spec.kind
                and prev.required == step_spec.required
            )
            is_gate_step = step_spec.kind in _VERIFICATION_GATE_STEP_KINDS
            can_skip = (
                step_consistent
                and provenance_verified
                and (workspace_unchanged if is_gate_step else True)
            )
            if can_skip and prev is not None:
                merged_steps.append(prev.model_copy(deep=True))
            else:
                merged_steps.append(
                    StepCheckpoint(
                        step_id=step_spec.step_id,
                        kind=step_spec.kind,
                        required=step_spec.required,
                        status="pending",
                    )
                )

        state = BatchRunState(
            run_id=stored.run_id,
            batch_name=spec.batch_name,
            spec_sha256=spec_sha,
            workspace_fingerprint_sha256=current_fingerprint,
            status="running",
            started_at=stored.started_at,
            finished_at=None,
            steps=merged_steps,
            exit_code=int(ExitCode.OK),
            fail_fast=effective_fail_fast,
            resumed=True,
            resumed_step_ids=[],
            provenance_event_id=None,
            checkpoint_path=str(stored_cp_path),
        )
    else:
        resolved_run_id = validate_run_id(run_id) if run_id is not None else generate_run_id()
        state = BatchRunState(
            run_id=resolved_run_id,
            batch_name=spec.batch_name,
            spec_sha256=spec_sha,
            workspace_fingerprint_sha256=compute_workspace_fingerprint(ws),
            status="running",
            started_at=utc_now_iso(),
            finished_at=None,
            steps=[
                StepCheckpoint(
                    step_id=s.step_id,
                    kind=s.kind,
                    required=s.required,
                    status="pending",
                )
                for s in spec.steps
            ],
            exit_code=int(ExitCode.OK),
            fail_fast=effective_fail_fast,
            resumed=False,
            resumed_step_ids=[],
            provenance_event_id=None,
            checkpoint_path=str(checkpoint_path_for(ws, resolved_run_id)),
        )

    cp_path = _save_checkpoint(ws, state)

    halted_by_fail_fast = False
    any_required_failed = False

    for idx, step_spec in enumerate(spec.steps):
        current_cp = state.steps[idx]
        if resume and current_cp.status == "passed":
            state.resumed_step_ids.append(step_spec.step_id)
            continue

        if halted_by_fail_fast:
            state.steps[idx] = StepCheckpoint(
                step_id=step_spec.step_id,
                kind=step_spec.kind,
                required=step_spec.required,
                status="skipped",
                exit_code=None,
                duration_ms=0.0,
                summary={"reason": "halted_by_fail_fast"},
                error=None,
            )
            cp_path = _save_checkpoint(ws, state)
            continue

        t0 = time.perf_counter()
        try:
            passed, step_exit_code, summary, error_msg = _execute_step(ws, step_spec)
        except Exception as exc:  # noqa: BLE001
            passed = False
            step_exit_code = ExitCode.ERROR
            summary = {"exception_type": type(exc).__name__}
            error_msg = redact_secrets(f"{type(exc).__name__}: {exc}")
        duration_ms = round((time.perf_counter() - t0) * 1000.0, 3)

        state.steps[idx] = StepCheckpoint(
            step_id=step_spec.step_id,
            kind=step_spec.kind,
            required=step_spec.required,
            status="passed" if passed else "failed",
            exit_code=int(step_exit_code),
            duration_ms=duration_ms,
            summary=summary,
            error=redact_secrets(error_msg) if error_msg else None,
        )
        cp_path = _save_checkpoint(ws, state)

        if not passed and step_spec.required:
            any_required_failed = True
            if effective_fail_fast:
                halted_by_fail_fast = True

    state.finished_at = utc_now_iso()
    if any_required_failed:
        state.status = "failed"
        state.exit_code = int(ExitCode.GATE_BLOCKED)
    else:
        state.status = "passed"
        state.exit_code = int(ExitCode.OK)

    # Pre-generate prov_id and capture post-run workspace fingerprint BEFORE single atomic write
    # so provenance output_sha256 matches the exact final checkpoint bytes on disk.
    prov_id = generate_prov_id()
    state.workspace_fingerprint_sha256 = compute_workspace_fingerprint(ws)
    state.provenance_event_id = prov_id
    state.checkpoint_path = str(checkpoint_path_for(ws, state.run_id))

    cp_path = _save_checkpoint(ws, state)
    checkpoint_sha = sha256_file(cp_path)

    passed_count = sum(1 for s in state.steps if s.status == "passed")
    failed_count = sum(1 for s in state.steps if s.status == "failed")
    skipped_count = sum(1 for s in state.steps if s.status == "skipped")

    params_sha = sha256_bytes(
        json.dumps(
            {
                "run_id": state.run_id,
                "spec_sha256": spec_sha,
                "resume": resume,
                "fail_fast": effective_fail_fast,
                "status": state.status,
            },
            sort_keys=True,
        ).encode("utf-8")
    )
    summary_note = _scrub_note(
        f"Headless batch '{spec.batch_name}' (run_id={state.run_id}, resume={resume}, "
        f"fail_fast={effective_fail_fast}, status={state.status}): "
        f"passed={passed_count}, failed={failed_count}, skipped={skipped_count}."
    )
    record_event(
        ws,
        activity_type="source_verify",
        tool_name="ri batch run",
        agent_kind="deterministic_tool",
        agent_id="ri-batch-runner",
        parameters_sha256=params_sha,
        input_sha256=spec_sha,
        output_sha256=checkpoint_sha,
        generated_entity_ids=[state.run_id],
        llm_involved=False,
        disclosure_category="none",
        human_verified=False,
        summary_note=summary_note,
        prov_id=prov_id,
    )
    return state


__all__ = [
    "BatchRunNotFoundError",
    "BatchRunnerError",
    "BatchSpecDriftError",
    "InvalidRunIdError",
    "batch_runs_dir",
    "checkpoint_path_for",
    "compute_workspace_fingerprint",
    "generate_run_id",
    "list_batch_runs",
    "load_batch_run",
    "run_batch",
    "validate_run_id",
]
