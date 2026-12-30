"""CLI commands for ADR-013 evaluation harness: ``ri eval <subcommand>``."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from research_intel.cli.app import GLOBAL_PARENT_PARSER

if TYPE_CHECKING:
    from research_intel.core.workspace import Workspace
    from research_intel.schemas.common import Locale

_DEFAULT_MAX_FAILURE_RATE: float = 0.05
_DEFAULT_MAX_SCORE_SPREAD: float = 10.0
_BENCHMARK_SUITES: tuple[str, ...] = (
    "all",
    "metafor",
    "dedup",
    "forensics",
    "screening",
    "pdf",
    "retrieval",
    "drift",
)
_BENCHMARK_FORMATS: tuple[str, ...] = ("json", "markdown")


def _try_open_workspace(
    explicit: str | None,
) -> tuple[Workspace | None, str | None, str | None, Locale | None]:
    from research_intel.core.workspace import Workspace

    ws: Workspace | None = None
    if explicit is not None:
        try:
            ws = Workspace.open(explicit)
        except FileNotFoundError as exc:
            return None, str(exc), None, None
    else:
        root = Workspace.find_root()
        if root is not None:
            ws = Workspace(root)

    ws_id: str | None = None
    locale: Locale | None = None
    if ws is not None:
        try:
            cfg = ws.load_config()
            ws_id = cfg.workspace_id
            locale = cfg.locale
        except Exception:  # noqa: BLE001
            pass
    return ws, None, ws_id, locale


def _maybe_write_out(out_arg: str | None, data: dict[str, Any]) -> None:
    if out_arg:
        from research_intel.core.io_utils import write_json

        out_path = Path(out_arg).resolve()
        write_json(out_path, data)
        data["output_path"] = str(out_path)


def handle_eval_list_tasks(args: argparse.Namespace) -> int:
    from research_intel.core.cli_envelope import emit_result
    from research_intel.evals.inspect_tasks import (
        is_inspect_ai_available,
        list_eval_tasks,
    )
    from research_intel.schemas.common import CliMessage, ExitCode

    command = "ri eval list-tasks"
    as_json = bool(getattr(args, "json", False))
    _, ws_err, ws_id, locale = _try_open_workspace(getattr(args, "workspace", None))
    if ws_err is not None:
        return emit_result(
            command,
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            errors=[CliMessage(code="WORKSPACE_NOT_FOUND", message=ws_err)],
        )

    try:
        tasks = list_eval_tasks(args.dataset)
    except (FileNotFoundError, ValueError) as exc:
        return emit_result(
            command,
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=ws_id,
            locale=locale,
            errors=[CliMessage(code="EVAL_DATASET_ERROR", message=str(exc))],
        )

    data: dict[str, Any] = {
        "count": len(tasks),
        "inspect_ai_available": is_inspect_ai_available(),
        "tasks": tasks,
    }
    _maybe_write_out(args.out, data)
    return emit_result(
        command,
        ok=True,
        exit_code=ExitCode.OK,
        as_json=as_json,
        workspace_id=ws_id,
        locale=locale,
        data=data,
    )


def handle_eval_metrics(args: argparse.Namespace) -> int:
    from research_intel.core.cli_envelope import emit_result
    from research_intel.core.io_utils import load_structured_input
    from research_intel.evals.metrics import (
        citation_metrics,
        evaluate_l3_gates,
        judge_calibration_kappa,
        pass_at_k,
        pass_hat_k,
    )
    from research_intel.schemas.common import CliMessage, ExitCode

    command = "ri eval metrics"
    as_json = bool(getattr(args, "json", False))
    _, ws_err, ws_id, locale = _try_open_workspace(getattr(args, "workspace", None))
    if ws_err is not None:
        return emit_result(
            command,
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            errors=[CliMessage(code="WORKSPACE_NOT_FOUND", message=ws_err)],
        )

    try:
        payload = load_structured_input(args.input, bool(args.stdin))
    except (FileNotFoundError, ValueError) as exc:
        return emit_result(
            command,
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=ws_id,
            locale=locale,
            errors=[CliMessage(code="INVALID_INPUT", message=str(exc))],
        )

    if not isinstance(payload, dict):
        return emit_result(
            command,
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=ws_id,
            locale=locale,
            errors=[
                CliMessage(
                    code="INVALID_INPUT",
                    message="Input payload for 'ri eval metrics' must be a JSON object.",
                )
            ],
        )

    try:
        data: dict[str, Any] = {}
        summary: dict[str, Any] = dict(payload.get("summary") or {})
        for key, val in payload.items():
            if key not in {
                "summary",
                "trials",
                "citations",
                "judge_calibration",
                "human_labels",
                "judge_labels",
                "predicted_citations",
                "gold_citations",
                "supported_flags",
            }:
                summary.setdefault(key, val)

        # Optional trial reliability metrics (pass@k / pass^k)
        trials_obj = payload.get("trials")
        if trials_obj is None and all(k in payload for k in ("n", "c", "k")):
            trials_obj = {"n": payload["n"], "c": payload["c"], "k": payload["k"]}
        if isinstance(trials_obj, dict):
            n = int(trials_obj["n"])
            c = int(trials_obj["c"])
            k = int(trials_obj["k"])
            raw_estimator = str(trials_obj.get("estimator", "plugin")).strip().lower()
            if raw_estimator == "plugin":
                estimator: Literal["plugin", "unbiased"] = "plugin"
            elif raw_estimator == "unbiased":
                estimator = "unbiased"
            else:
                raise ValueError(
                    f"Unsupported pass_hat_k estimator {raw_estimator!r}; "
                    "expected 'plugin' or 'unbiased'."
                )
            p_at_k = pass_at_k(n, c, k)
            p_hat_k = pass_hat_k(n, c, k, estimator=estimator)
            data["trials"] = {
                "n": n,
                "c": c,
                "k": k,
                "estimator": estimator,
                "pass_at_k": p_at_k,
                "pass_hat_k": p_hat_k,
            }
            if k == 3:
                summary.setdefault("pass_hat_3", p_hat_k)
                summary.setdefault("pass_at_3", p_at_k)

        # Optional citation metrics computation
        cit_obj = payload.get("citations")
        if cit_obj is None and "predicted_citations" in payload and "gold_citations" in payload:
            cit_obj = payload
        if isinstance(cit_obj, dict) and "predicted_citations" in cit_obj:
            cit_res = citation_metrics(
                cit_obj["predicted_citations"],
                cit_obj.get("gold_citations", []),
                cit_obj.get("supported_flags", []),
                fabricated_citations=cit_obj.get("fabricated_citations"),
                verified_citations=cit_obj.get("verified_citations"),
                fabricated_count=cit_obj.get("fabricated_count"),
                caught_defects=cit_obj.get("caught_defects"),
                total_defects=cit_obj.get("total_defects"),
            )
            data["citation_metrics"] = cit_res
            summary.setdefault("citation_precision", cit_res["citation_precision"])
            summary.setdefault("citation_recall", cit_res["citation_recall"])
            summary.setdefault("unsupported_claim_rate", cit_res["unsupported_claim_rate"])
            summary.setdefault("fabricated_doi_rate", cit_res["fabricated_doi_rate"])
            if cit_res["reviewer_catch_rate"] is not None:
                summary.setdefault("reviewer_catch_rate", cit_res["reviewer_catch_rate"])

        # Optional human-judge calibration kappa
        judge_obj = payload.get("judge_calibration")
        if judge_obj is None and "human_labels" in payload and "judge_labels" in payload:
            judge_obj = payload
        if isinstance(judge_obj, dict) and "human_labels" in judge_obj:
            cal_res = judge_calibration_kappa(
                judge_obj["human_labels"],
                judge_obj["judge_labels"],
                threshold=float(judge_obj.get("threshold", 0.80)),
                min_samples=int(judge_obj.get("min_samples", 20)),
            )
            data["judge_calibration"] = cal_res
            summary.setdefault("judge_kappa", cal_res["kappa"])

        gates_res = evaluate_l3_gates(summary)
        data["l3_gates"] = gates_res
    except (ValueError, TypeError, KeyError) as exc:
        return emit_result(
            command,
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=ws_id,
            locale=locale,
            errors=[CliMessage(code="METRICS_COMPUTATION_ERROR", message=str(exc))],
        )

    _maybe_write_out(args.out, data)
    if args.metrics_only or gates_res["ok"]:
        return emit_result(
            command,
            ok=True,
            exit_code=ExitCode.OK,
            as_json=as_json,
            workspace_id=ws_id,
            locale=locale,
            data=data,
        )

    errors = [
        CliMessage(
            code="L3_GATE_BLOCKED",
            message=(
                f"ADR-013 L3 gate {gate_name!r} failed: "
                f"{gates_res['checks'][gate_name]['reason']}"
            ),
            details=gates_res["checks"][gate_name],
        )
        for gate_name in gates_res["failed_gates"]
    ]
    return emit_result(
        command,
        ok=False,
        exit_code=ExitCode.GATE_BLOCKED,
        as_json=as_json,
        workspace_id=ws_id,
        locale=locale,
        errors=errors,
        data=data,
    )


def handle_eval_mast(args: argparse.Namespace) -> int:
    from research_intel.core.cli_envelope import emit_result
    from research_intel.evals.mast_scanner import scan_mast_health
    from research_intel.schemas.common import CliMessage, ExitCode

    command = "ri eval mast"
    as_json = bool(getattr(args, "json", False))
    ws, ws_err, ws_id, locale = _try_open_workspace(getattr(args, "workspace", None))
    if ws_err is not None:
        return emit_result(
            command,
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            errors=[CliMessage(code="WORKSPACE_NOT_FOUND", message=ws_err)],
        )

    traces_dir = args.traces_dir
    if ws is None and traces_dir is None:
        return emit_result(
            command,
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            errors=[
                CliMessage(
                    code="WORKSPACE_OR_TRACES_REQUIRED",
                    message=(
                        "No workspace found and no '--traces-dir' specified for MAST trace scan."
                    ),
                    remediation="Pass '--workspace <dir>' or '--traces-dir <dir>'.",
                )
            ],
        )

    if traces_dir is not None and not Path(traces_dir).is_dir():
        return emit_result(
            command,
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=ws_id,
            locale=locale,
            errors=[
                CliMessage(
                    code="TRACES_DIR_NOT_FOUND",
                    message=f"Traces directory not found: {traces_dir}",
                )
            ],
        )

    try:
        report = scan_mast_health(
            ws,
            traces_dir=traces_dir,
            max_failure_rate=float(args.max_failure_rate),
        )
    except ValueError as exc:
        return emit_result(
            command,
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=ws_id,
            locale=locale,
            errors=[CliMessage(code="MAST_SCAN_ERROR", message=str(exc))],
        )

    _maybe_write_out(args.out, report)
    if report["ok"]:
        warnings = [
            CliMessage(
                code=str(f["code"]),
                message=f"[{f['category']}] {f['message']}",
                details=f,
            )
            for f in report["findings"]
        ]
        return emit_result(
            command,
            ok=True,
            exit_code=ExitCode.OK,
            as_json=as_json,
            workspace_id=ws_id,
            locale=locale,
            warnings=warnings,
            data=report,
        )

    errors = [
        CliMessage(
            code=str(f["code"]),
            message=f"[{f['category']}] {f['message']}",
            details=f,
        )
        for f in report["findings"]
    ]
    return emit_result(
        command,
        ok=False,
        exit_code=ExitCode.GATE_BLOCKED,
        as_json=as_json,
        workspace_id=ws_id,
        locale=locale,
        errors=errors,
        data=report,
    )


def handle_eval_parity(args: argparse.Namespace) -> int:
    from research_intel.core.cli_envelope import emit_result
    from research_intel.core.io_utils import load_structured_input
    from research_intel.evals.parity import score_three_host_parity
    from research_intel.schemas.common import CliMessage, ExitCode

    command = "ri eval parity"
    as_json = bool(getattr(args, "json", False))
    _, ws_err, ws_id, locale = _try_open_workspace(getattr(args, "workspace", None))
    if ws_err is not None:
        return emit_result(
            command,
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            errors=[CliMessage(code="WORKSPACE_NOT_FOUND", message=ws_err)],
        )

    try:
        payload = load_structured_input(args.input, bool(args.stdin))
    except (FileNotFoundError, ValueError) as exc:
        return emit_result(
            command,
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=ws_id,
            locale=locale,
            errors=[CliMessage(code="INVALID_INPUT", message=str(exc))],
        )

    if not isinstance(payload, dict):
        return emit_result(
            command,
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=ws_id,
            locale=locale,
            errors=[
                CliMessage(
                    code="INVALID_INPUT",
                    message="Input payload for 'ri eval parity' must be a JSON object.",
                )
            ],
        )

    runs_by_host = payload.get("runs_by_host", payload)
    if not isinstance(runs_by_host, dict):
        return emit_result(
            command,
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=ws_id,
            locale=locale,
            errors=[
                CliMessage(
                    code="INVALID_INPUT",
                    message="'runs_by_host' must be a JSON object mapping host names to run lists.",
                )
            ],
        )

    try:
        report = score_three_host_parity(
            runs_by_host,
            max_allowed_spread=float(args.max_spread),
        )
    except (ValueError, TypeError) as exc:
        return emit_result(
            command,
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=ws_id,
            locale=locale,
            errors=[CliMessage(code="PARITY_EVAL_ERROR", message=str(exc))],
        )

    _maybe_write_out(args.out, report)
    if report["ok"]:
        return emit_result(
            command,
            ok=True,
            exit_code=ExitCode.OK,
            as_json=as_json,
            workspace_id=ws_id,
            locale=locale,
            data=report,
        )

    errors = [
        CliMessage(
            code=str(f.get("code", "PARITY_FAILED")),
            message=str(f.get("message", "3-host parity gate failed.")),
            details=f,
        )
        for f in report["failures"]
    ]
    return emit_result(
        command,
        ok=False,
        exit_code=ExitCode.GATE_BLOCKED,
        as_json=as_json,
        workspace_id=ws_id,
        locale=locale,
        errors=errors,
        data=report,
    )


def handle_eval_score_offline(args: argparse.Namespace) -> int:
    from research_intel.core.cli_envelope import emit_result
    from research_intel.core.io_utils import load_structured_input
    from research_intel.evals.inspect_tasks import score_trajectory_offline
    from research_intel.schemas.common import CliMessage, ExitCode

    command = "ri eval score-offline"
    as_json = bool(getattr(args, "json", False))
    _, ws_err, ws_id, locale = _try_open_workspace(getattr(args, "workspace", None))
    if ws_err is not None:
        return emit_result(
            command,
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            errors=[CliMessage(code="WORKSPACE_NOT_FOUND", message=ws_err)],
        )

    try:
        payload = load_structured_input(args.input, bool(args.stdin))
    except (FileNotFoundError, ValueError) as exc:
        return emit_result(
            command,
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=ws_id,
            locale=locale,
            errors=[CliMessage(code="INVALID_INPUT", message=str(exc))],
        )

    if not isinstance(payload, dict):
        return emit_result(
            command,
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=ws_id,
            locale=locale,
            errors=[
                CliMessage(
                    code="INVALID_INPUT",
                    message="Submission payload for 'ri eval score-offline' must be a JSON object.",
                )
            ],
        )

    try:
        report = score_trajectory_offline(
            args.task_id,
            payload,
            dataset_path=args.dataset,
        )
    except KeyError as exc:
        return emit_result(
            command,
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=ws_id,
            locale=locale,
            errors=[CliMessage(code="UNKNOWN_EVAL_TASK", message=str(exc))],
        )
    except (FileNotFoundError, ValueError, TypeError) as exc:
        return emit_result(
            command,
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=ws_id,
            locale=locale,
            errors=[CliMessage(code="SCORE_OFFLINE_ERROR", message=str(exc))],
        )

    _maybe_write_out(args.out, report)
    if report["ok"]:
        return emit_result(
            command,
            ok=True,
            exit_code=ExitCode.OK,
            as_json=as_json,
            workspace_id=ws_id,
            locale=locale,
            data=report,
        )

    errors = [
        CliMessage(
            code=str(f["code"]),
            message=str(f["message"]),
            details=f,
        )
        for f in report["hard_failures"]
    ]
    return emit_result(
        command,
        ok=False,
        exit_code=ExitCode.GATE_BLOCKED,
        as_json=as_json,
        workspace_id=ws_id,
        locale=locale,
        errors=errors,
        data=report,
    )


def _format_benchmark_human(
    report: dict[str, Any],
    *,
    command: str,
    ok: bool,
    exit_code: int,
) -> str:
    from research_intel.core.cli_envelope import render_table

    status_label = "OK" if ok else f"ERROR ({exit_code})"
    lines = [
        f"[{status_label}] {command}",
        f"  engine_version : {report['engine_version']}",
        f"  schema_version : {report['schema_version']}",
        f"  python_version : {report['python_version']}",
        f"  suite_filter   : {report['suite_filter']}",
        f"  dataset_sha256 : {report['dataset_sha256']}",
        f"  duration_ms    : {float(report['duration_ms']):.2f}",
        f"  all_passed     : {'yes' if report['all_passed'] else 'no'} "
        f"({report['passed_count']}/{report['total_count']})",
    ]
    if report.get("output_path"):
        lines.append(f"  output_path    : {report['output_path']}")
    rows = [
        [
            item["suite"],
            "PASS" if item["passed"] else "FAIL",
            f"{float(item['duration_ms']):.2f}",
            item["summary"],
        ]
        for item in report.get("suites", [])
    ]
    lines.append("  suites:")
    lines.append(render_table(["Suite", "Status", "Time(ms)", "Summary"], rows, indent="    "))
    return "\n".join(lines)


def handle_eval_benchmark(args: argparse.Namespace) -> int:
    from research_intel.core.cli_envelope import emit_result, sanitize_json_value
    from research_intel.core.cli_helpers import emit_permission_error
    from research_intel.core.io_utils import write_json, write_text_utf8
    from research_intel.evals.benchmarks import (
        render_benchmarks_markdown,
        run_benchmarks,
    )
    from research_intel.schemas.common import CliMessage, ExitCode

    command = "ri eval benchmark"
    as_json = bool(getattr(args, "json", False))
    quiet = bool(getattr(args, "quiet", False))
    suite = str(getattr(args, "suite", "all"))
    fmt = str(getattr(args, "format", "json"))
    strict = bool(getattr(args, "strict", False))
    out_arg: str | None = getattr(args, "out", None)

    _, ws_err, ws_id, locale = _try_open_workspace(getattr(args, "workspace", None))
    if ws_err is not None:
        return emit_result(
            command,
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            errors=[CliMessage(code="WORKSPACE_NOT_FOUND", message=ws_err)],
        )

    try:
        result = run_benchmarks(suite=suite)
    except ValueError as exc:
        return emit_result(
            command,
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=ws_id,
            locale=locale,
            errors=[CliMessage(code="INVALID_BENCHMARK_SUITE", message=str(exc))],
        )

    file_payload: dict[str, Any] = sanitize_json_value(result.to_dict())
    markdown_text: str | None = (
        render_benchmarks_markdown(result) if fmt == "markdown" else None
    )
    data: dict[str, Any] = dict(file_payload)
    data["format"] = fmt
    if markdown_text is not None:
        data["markdown"] = markdown_text

    if out_arg:
        out_path = Path(out_arg).resolve()
        try:
            if fmt == "markdown" and markdown_text is not None:
                write_text_utf8(out_path, markdown_text)
            else:
                write_json(out_path, file_payload)
        except PermissionError as exc:
            return emit_permission_error(
                command,
                exc,
                path=out_path,
                as_json=as_json,
                workspace_id=ws_id,
                locale=locale,
            )
        except OSError as exc:
            return emit_result(
                command,
                ok=False,
                exit_code=ExitCode.USAGE_ERROR,
                as_json=as_json,
                workspace_id=ws_id,
                locale=locale,
                errors=[
                    CliMessage(
                        code="BENCHMARK_WRITE_ERROR",
                        message=f"Could not write benchmark output to {out_path}: {exc}",
                    )
                ],
            )
        data["output_path"] = str(out_path)

    failed_messages = [
        CliMessage(
            code="BENCHMARK_THRESHOLD_FAILED",
            message=(
                f"Benchmark suite {item.suite!r} failed threshold(s): "
                f"{'; '.join(item.failures)}"
            ),
            details={"suite": item.suite, "failures": item.failures, "metrics": item.metrics},
            remediation=f"Inspect '{command} --suite {item.suite} --json' for failing metrics.",
        )
        for item in result.suites
        if not item.passed
    ]

    strict_blocked = strict and not result.all_passed
    ok = not strict_blocked
    exit_code = ExitCode.GATE_BLOCKED if strict_blocked else ExitCode.OK
    errors = failed_messages if strict_blocked else []
    warnings = [] if strict_blocked else failed_messages

    human_text: str | None = None
    if not as_json:
        if fmt == "markdown" and markdown_text is not None:
            human_text = markdown_text.rstrip("\n")
        else:
            human_text = _format_benchmark_human(
                data,
                command=command,
                ok=ok,
                exit_code=int(exit_code),
            )

    return emit_result(
        command,
        ok=ok,
        exit_code=exit_code,
        as_json=as_json,
        workspace_id=ws_id,
        locale=locale,
        warnings=warnings,
        errors=errors,
        human_text=human_text,
        quiet=quiet,
        data=data,
    )


def _add_io_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--input", default=None, help="UTF-8 JSON/YAML input file path (or '-').")
    parser.add_argument("--stdin", action="store_true", help="Read UTF-8 JSON/YAML from stdin.")
    parser.add_argument("--out", default=None, help="Optional output JSON file path.")


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Register ``ri eval (list-tasks|metrics|mast|parity|score-offline|benchmark)``."""
    p_eval = subparsers.add_parser(
        "eval",
        parents=[GLOBAL_PARENT_PARSER],
        help=(
            "ADR-013 evaluation metrics, MAST trace scanner, 3-host parity, "
            "L3 offline scorer, and golden scientific benchmarks."
        ),
    )

    def _missing_eval_subcommand(args: argparse.Namespace) -> int:
        from research_intel.core.cli_helpers import make_missing_subcommand_handler

        return make_missing_subcommand_handler(
            p_eval,
            "ri eval",
            valid_subcommands=(
                "list-tasks",
                "metrics",
                "mast",
                "parity",
                "score-offline",
                "benchmark",
            ),
        )(args)

    p_eval.set_defaults(handler=_missing_eval_subcommand)
    sub = p_eval.add_subparsers(
        dest="eval_action",
        metavar="<list-tasks|metrics|mast|parity|score-offline|benchmark>",
    )

    p_list = sub.add_parser(
        "list-tasks",
        parents=[GLOBAL_PARENT_PARSER],
        help="List declarative L3 golden evaluation tasks (GT-01..GT-05).",
    )
    p_list.add_argument("--dataset", default=None, help="Optional custom golden_tasks.json path.")
    p_list.add_argument("--out", default=None, help="Optional output JSON file path.")
    p_list.set_defaults(handler=handle_eval_list_tasks)

    p_metrics = sub.add_parser(
        "metrics",
        parents=[GLOBAL_PARENT_PARSER],
        help="Compute pass@k/pass^k, citation metrics, judge kappa, and evaluate ADR-013 L3 gates.",
    )
    _add_io_args(p_metrics)
    p_metrics.add_argument(
        "--metrics-only",
        action="store_true",
        help="Emit computed metrics with exit 0 even if L3 release gates are not yet met.",
    )
    p_metrics.set_defaults(handler=handle_eval_metrics)

    p_mast = sub.add_parser(
        "mast",
        parents=[GLOBAL_PARENT_PARSER],
        help="Scan provenance, workflow gates, and trace JSONL files for MAST FM-1/FM-2/FM-3.",
    )
    p_mast.add_argument(
        "--traces-dir",
        default=None,
        help="Optional trace JSONL directory (defaults to workspace .research/traces).",
    )
    p_mast.add_argument(
        "--max-failure-rate",
        type=float,
        default=_DEFAULT_MAX_FAILURE_RATE,
        help=f"Maximum allowed MAST trial failure rate (default: {_DEFAULT_MAX_FAILURE_RATE}).",
    )
    p_mast.add_argument("--out", default=None, help="Optional output JSON file path.")
    p_mast.set_defaults(handler=handle_eval_mast)

    p_parity = sub.add_parser(
        "parity",
        parents=[GLOBAL_PARENT_PARSER],
        help="Score 3-host parity across Claude Code, OpenAI Codex, and Google Antigravity.",
    )
    _add_io_args(p_parity)
    p_parity.add_argument(
        "--max-spread",
        type=float,
        default=_DEFAULT_MAX_SCORE_SPREAD,
        help=f"Max allowed cross-host quality score spread (default: {_DEFAULT_MAX_SCORE_SPREAD}).",
    )
    p_parity.set_defaults(handler=handle_eval_parity)

    p_score = sub.add_parser(
        "score-offline",
        parents=[GLOBAL_PARENT_PARSER],
        help="Deterministically score an L3 golden task submission offline (zero LLM calls).",
    )
    p_score.add_argument(
        "--task-id",
        required=True,
        help="Golden task identifier (e.g. GT-01..GT-05).",
    )
    p_score.add_argument("--dataset", default=None, help="Optional custom golden_tasks.json path.")
    _add_io_args(p_score)
    p_score.set_defaults(handler=handle_eval_score_offline)

    p_bench = sub.add_parser(
        "benchmark",
        parents=[GLOBAL_PARENT_PARSER],
        help=(
            "Run deterministic offline golden scientific accuracy benchmarks "
            "(metafor, dedup, forensics, screening, pdf, retrieval, drift)."
        ),
    )
    p_bench.add_argument(
        "--suite",
        choices=list(_BENCHMARK_SUITES),
        default="all",
        help="Benchmark suite to run (default: all).",
    )
    p_bench.add_argument(
        "--format",
        choices=list(_BENCHMARK_FORMATS),
        default="json",
        help="Output payload format for report/file export ('json' or 'markdown', default: json).",
    )
    p_bench.add_argument(
        "--out",
        default=None,
        help="Optional output path for JSON or Markdown benchmark report.",
    )
    p_bench.add_argument(
        "--strict",
        action="store_true",
        help="Exit with code 4 (GATE_BLOCKED) if any benchmark suite fails its threshold.",
    )
    p_bench.set_defaults(handler=handle_eval_benchmark)

