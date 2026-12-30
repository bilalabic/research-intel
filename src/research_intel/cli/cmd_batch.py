"""CLI commands for optional headless Layer 1 batch pipelines: ``ri batch <subcommand>``."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import TYPE_CHECKING, Any

from research_intel.cli.app import GLOBAL_PARENT_PARSER

if TYPE_CHECKING:
    from research_intel.batch.spec import BatchSpec
    from research_intel.core.workspace import Workspace


def _try_open_optional_ws(explicit: str | None) -> tuple[Workspace | None, str | None]:
    from research_intel.core.workspace import Workspace

    if explicit is not None:
        try:
            return Workspace.open(explicit), None
        except FileNotFoundError as exc:
            return None, str(exc)
    root = Workspace.find_root()
    return (Workspace(root), None) if root is not None else (None, None)


def _open_ws_for_batch_run(
    explicit_workspace: str | None,
    spec: BatchSpec,
    spec_path: Path,
) -> Workspace:
    from research_intel.core.workspace import Workspace

    # Always honor explicit --workspace over spec.workspace_path
    if explicit_workspace is not None:
        return Workspace.open(explicit_workspace)
    if spec.workspace_path:
        raw_str = spec.workspace_path.strip()
        if "\x00" in raw_str or raw_str.startswith(("\\\\", "//")):
            raise ValueError(f"Unsafe or network workspace_path in batch spec: {raw_str!r}")
        raw = Path(raw_str)
        if raw.is_absolute():
            return Workspace.open(raw)
        rel_to_spec = (spec_path.resolve().parent / raw).resolve()
        if (rel_to_spec / "workspace.json").is_file():
            return Workspace.open(rel_to_spec)
        return Workspace.open(raw)
    return Workspace.open(None)


def handle_batch_validate(args: argparse.Namespace) -> int:
    from research_intel.batch.prefect_flow import is_prefect_available
    from research_intel.batch.spec import compute_spec_sha256, load_batch_spec
    from research_intel.core.cli_envelope import emit_result
    from research_intel.core.cli_helpers import extract_workspace_meta
    from research_intel.schemas.common import CliMessage, ExitCode

    command = "ri batch validate"
    as_json = bool(getattr(args, "json", False))
    ws, ws_err = _try_open_optional_ws(getattr(args, "workspace", None))
    if ws_err is not None:
        return emit_result(
            command,
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            errors=[
                CliMessage(
                    code="WORKSPACE_NOT_FOUND",
                    message=ws_err,
                    remediation="Run 'ri init' or pass '--workspace <dir>'.",
                )
            ],
        )

    ws_id, locale, gates = extract_workspace_meta(ws)
    spec_path = Path(args.spec)
    try:
        spec = load_batch_spec(spec_path)
    except FileNotFoundError as exc:
        return emit_result(
            command,
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=ws_id,
            locale=locale,
            capability_gates=gates,
            errors=[CliMessage(code="BATCH_SPEC_NOT_FOUND", message=str(exc))],
        )
    except ValueError as exc:
        return emit_result(
            command,
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=ws_id,
            locale=locale,
            capability_gates=gates,
            errors=[CliMessage(code="INVALID_BATCH_SPEC", message=str(exc))],
        )

    spec_sha = compute_spec_sha256(spec)
    data: dict[str, Any] = {
        "valid": True,
        "spec_path": str(spec_path.resolve()),
        "spec_sha256": spec_sha,
        "schema_version": spec.schema_version,
        "batch_name": spec.batch_name,
        "workspace_path": spec.workspace_path,
        "fail_fast": spec.fail_fast,
        "steps_count": len(spec.steps),
        "steps": [s.model_dump(mode="json") for s in spec.steps],
        "prefect_available": is_prefect_available(),
    }
    return emit_result(
        command,
        ok=True,
        exit_code=ExitCode.OK,
        as_json=as_json,
        workspace_id=ws_id,
        locale=locale,
        capability_gates=gates,
        data=data,
    )


def handle_batch_run(args: argparse.Namespace) -> int:
    from research_intel.batch.prefect_flow import is_prefect_available
    from research_intel.batch.runner import BatchRunnerError, run_batch
    from research_intel.batch.spec import load_batch_spec
    from research_intel.core.cli_envelope import emit_result
    from research_intel.core.cli_helpers import extract_workspace_meta
    from research_intel.schemas.common import CliMessage, ExitCode

    command = "ri batch run"
    as_json = bool(getattr(args, "json", False))
    spec_path = Path(args.spec)

    try:
        spec = load_batch_spec(spec_path)
    except FileNotFoundError as exc:
        return emit_result(
            command,
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            errors=[CliMessage(code="BATCH_SPEC_NOT_FOUND", message=str(exc))],
        )
    except ValueError as exc:
        return emit_result(
            command,
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            errors=[CliMessage(code="INVALID_BATCH_SPEC", message=str(exc))],
        )

    try:
        ws = _open_ws_for_batch_run(getattr(args, "workspace", None), spec, spec_path)
    except ValueError as exc:
        return emit_result(
            command,
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            errors=[CliMessage(code="INVALID_WORKSPACE_PATH", message=str(exc))],
        )
    except FileNotFoundError as exc:
        return emit_result(
            command,
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            errors=[
                CliMessage(
                    code="WORKSPACE_NOT_FOUND",
                    message=str(exc),
                    remediation="Run 'ri init', pass '--workspace <dir>', or set workspace_path.",
                )
            ],
        )

    ws_id, locale, gates = extract_workspace_meta(ws)
    fail_fast_override: bool | None = False if bool(args.no_fail_fast) else None

    try:
        state = run_batch(
            ws,
            spec,
            run_id=args.run_id,
            resume=bool(args.resume),
            fail_fast=fail_fast_override,
        )
    except BatchRunnerError as exc:
        return emit_result(
            command,
            ok=False,
            exit_code=exc.exit_code,
            as_json=as_json,
            workspace_id=ws_id,
            locale=locale,
            capability_gates=gates,
            errors=[
                CliMessage(
                    code=exc.code,
                    message=str(exc),
                    remediation=exc.remediation,
                )
            ],
        )

    ws_id, locale, gates = extract_workspace_meta(ws)
    errors: list[CliMessage] = []
    warnings: list[CliMessage] = []
    for step in state.steps:
        if step.status == "failed":
            msg = CliMessage(
                code="BATCH_STEP_FAILED" if step.required else "OPTIONAL_STEP_FAILED",
                message=(
                    f"Step '{step.step_id}' ({step.kind}) failed: "
                    f"{step.error or 'see step summary'}"
                ),
                details={"step_id": step.step_id, "kind": step.kind, "exit_code": step.exit_code},
            )
            if step.required:
                errors.append(msg)
            else:
                warnings.append(msg)

    ok = state.status == "passed"
    total_ms = round(sum(s.duration_ms for s in state.steps), 3)
    return emit_result(
        command,
        ok=ok,
        exit_code=ExitCode(state.exit_code),
        as_json=as_json,
        workspace_id=ws_id,
        locale=locale,
        capability_gates=gates,
        provenance_event_id=state.provenance_event_id,
        warnings=warnings,
        errors=errors,
        telemetry={
            "total_duration_ms": total_ms,
            "steps_count": len(state.steps),
            "resumed_steps_count": len(state.resumed_step_ids),
            "prefect_available": is_prefect_available(),
        },
        data=state.model_dump(mode="json"),
    )


def handle_batch_status(args: argparse.Namespace) -> int:
    from research_intel.batch.prefect_flow import is_prefect_available
    from research_intel.batch.runner import (
        BatchRunnerError,
        batch_runs_dir,
        list_batch_runs,
        load_batch_run,
    )
    from research_intel.core.cli_envelope import emit_result
    from research_intel.core.cli_helpers import extract_workspace_meta
    from research_intel.core.workspace import Workspace
    from research_intel.schemas.common import CliMessage, ExitCode

    command = "ri batch status"
    as_json = bool(getattr(args, "json", False))
    try:
        ws = Workspace.open(getattr(args, "workspace", None))
    except FileNotFoundError as exc:
        return emit_result(
            command,
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            errors=[
                CliMessage(
                    code="WORKSPACE_NOT_FOUND",
                    message=str(exc),
                    remediation="Run 'ri init' or pass '--workspace <dir>'.",
                )
            ],
        )

    ws_id, locale, gates = extract_workspace_meta(ws)
    runs_dir_str = str(batch_runs_dir(ws))

    if args.run_id:
        try:
            run_state = load_batch_run(ws, args.run_id)
        except BatchRunnerError as exc:
            return emit_result(
                command,
                ok=False,
                exit_code=exc.exit_code,
                as_json=as_json,
                workspace_id=ws_id,
                locale=locale,
                capability_gates=gates,
                errors=[
                    CliMessage(
                        code=exc.code,
                        message=str(exc),
                        remediation=exc.remediation,
                    )
                ],
            )
        return emit_result(
            command,
            ok=True,
            exit_code=ExitCode.OK,
            as_json=as_json,
            workspace_id=ws_id,
            locale=locale,
            capability_gates=gates,
            data={
                "run": run_state.model_dump(mode="json"),
                "runs_dir": runs_dir_str,
                "prefect_available": is_prefect_available(),
            },
        )

    runs = list_batch_runs(ws)
    return emit_result(
        command,
        ok=True,
        exit_code=ExitCode.OK,
        as_json=as_json,
        workspace_id=ws_id,
        locale=locale,
        capability_gates=gates,
        data={
            "count": len(runs),
            "latest": runs[0].model_dump(mode="json") if runs else None,
            "runs": [r.model_dump(mode="json") for r in runs],
            "runs_dir": runs_dir_str,
            "prefect_available": is_prefect_available(),
        },
    )


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Register ``ri batch validate|run|status`` commands."""
    p_batch = subparsers.add_parser(
        "batch",
        parents=[GLOBAL_PARENT_PARSER],
        help="Validate, run, resume, and inspect headless Layer 0 batch pipelines.",
    )

    def _missing_batch_subcommand(args: argparse.Namespace) -> int:
        from research_intel.core.cli_helpers import make_missing_subcommand_handler

        return make_missing_subcommand_handler(
            p_batch,
            "ri batch",
            valid_subcommands=("validate", "run", "status"),
        )(args)

    p_batch.set_defaults(handler=_missing_batch_subcommand)
    sub = p_batch.add_subparsers(
        dest="batch_action",
        metavar="<validate|run|status>",
    )

    p_val = sub.add_parser(
        "validate",
        parents=[GLOBAL_PARENT_PARSER],
        help="Validate a declarative YAML or JSON batch pipeline specification.",
    )
    p_val.add_argument("--spec", required=True, metavar="FILE", help="Batch spec YAML/JSON file.")
    p_val.set_defaults(handler=handle_batch_validate)

    p_run = sub.add_parser(
        "run",
        parents=[GLOBAL_PARENT_PARSER],
        help="Execute or resume a deterministic Layer 0 headless batch pipeline.",
    )
    p_run.add_argument("--spec", required=True, metavar="FILE", help="Batch spec YAML/JSON file.")
    p_run.add_argument("--run-id", default=None, metavar="ID", help="Explicit batch run ID.")
    p_run.add_argument(
        "--resume",
        action="store_true",
        help="Resume a previous run, skipping steps already checkpointed as passed.",
    )
    p_run.add_argument(
        "--no-fail-fast",
        action="store_true",
        help="Continue executing remaining steps even if a required step fails.",
    )
    p_run.set_defaults(handler=handle_batch_run)

    p_status = sub.add_parser(
        "status",
        parents=[GLOBAL_PARENT_PARSER],
        help="Inspect persisted batch run checkpoints under .research/batch-runs/.",
    )
    p_status.add_argument(
        "--run-id",
        default=None,
        metavar="ID",
        help="Inspect one specific batch run ID (defaults to listing all runs).",
    )
    p_status.set_defaults(handler=handle_batch_status)
