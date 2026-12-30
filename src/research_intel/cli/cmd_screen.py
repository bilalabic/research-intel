"""CLI command group ``ri screen`` for PRISMA 2020 isolated dual-screener workflows."""

from __future__ import annotations

import argparse
from typing import Any

from research_intel.cli.app import GLOBAL_PARENT_PARSER


def _load_dict_input(
    args: argparse.Namespace,
    command: str,
    *,
    workspace_id: str | None,
    locale: Any,
) -> tuple[dict[str, Any] | None, int | None]:
    from research_intel.core.cli_envelope import emit_result
    from research_intel.core.io_utils import load_structured_input
    from research_intel.schemas.common import CliMessage, ExitCode

    as_json = bool(getattr(args, "json", False))
    try:
        payload = load_structured_input(
            getattr(args, "input", None),
            bool(getattr(args, "stdin", False)),
        )
    except (FileNotFoundError, ValueError) as exc:
        code = emit_result(
            command,
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=workspace_id,
            locale=locale,
            errors=[
                CliMessage(
                    code="INVALID_INPUT",
                    message=str(exc),
                    remediation="Provide a UTF-8 JSON/YAML object via '--input FILE' or '--stdin'.",
                )
            ],
        )
        return None, code
    if not isinstance(payload, dict):
        code = emit_result(
            command,
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=workspace_id,
            locale=locale,
            errors=[
                CliMessage(
                    code="INVALID_INPUT",
                    message=f"{command} payload must be a JSON/YAML object.",
                )
            ],
        )
        return None, code
    return payload, None


def handle_screen_init_rubric(args: argparse.Namespace) -> int:
    from pydantic import ValidationError

    from research_intel.audit.screening import ScreeningError, init_rubric
    from research_intel.core.cli_envelope import emit_result
    from research_intel.core.cli_helpers import open_workspace_and_config
    from research_intel.schemas.common import CliMessage, ExitCode

    cmd = "ri screen init-rubric"
    as_json = bool(getattr(args, "json", False))
    quiet = bool(getattr(args, "quiet", False))
    ws, cfg, err = open_workspace_and_config(args, cmd)
    if ws is None or cfg is None:
        return err or int(ExitCode.USAGE_ERROR)

    payload, in_err = _load_dict_input(
        args, cmd, workspace_id=cfg.workspace_id, locale=cfg.locale
    )
    if in_err is not None or payload is None:
        return in_err or int(ExitCode.USAGE_ERROR)

    try:
        res = init_rubric(ws, payload)
    except ValidationError as exc:
        return emit_result(
            cmd,
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=cfg.workspace_id,
            locale=cfg.locale,
            errors=[
                CliMessage(
                    code="SCREENING_RUBRIC_SCHEMA_ERROR",
                    message="ScreeningRubric validation failed.",
                    details={"validation_errors": exc.errors(include_url=False)},
                )
            ],
        )
    except ScreeningError as exc:
        return emit_result(
            cmd,
            ok=False,
            exit_code=exc.exit_code,
            as_json=as_json,
            workspace_id=cfg.workspace_id,
            locale=cfg.locale,
            errors=[CliMessage(code=exc.code, message=str(exc), details=exc.details)],
        )

    return emit_result(
        cmd,
        ok=True,
        exit_code=ExitCode.OK,
        as_json=as_json,
        workspace_id=cfg.workspace_id,
        locale=cfg.locale,
        provenance_event_id=res["provenance_event_id"],
        quiet=quiet,
        data=res,
    )


def handle_screen_prepare(args: argparse.Namespace) -> int:
    from research_intel.audit.screening import ScreeningError, prepare_screening
    from research_intel.core.cli_envelope import emit_result
    from research_intel.core.cli_helpers import open_workspace_and_config
    from research_intel.schemas.common import CliMessage, ExitCode

    cmd = "ri screen prepare"
    as_json = bool(getattr(args, "json", False))
    quiet = bool(getattr(args, "quiet", False))
    ws, cfg, err = open_workspace_and_config(args, cmd)
    if ws is None or cfg is None:
        return err or int(ExitCode.USAGE_ERROR)

    try:
        res = prepare_screening(
            ws,
            stage=args.stage,
            slot=args.slot,
            batch_size=getattr(args, "batch_size", None),
            auto_advance_uncertain=bool(getattr(args, "auto_advance_uncertain", False)),
            prioritize=bool(getattr(args, "prioritize", False)),
            ranker=str(getattr(args, "ranker", "auto")),
            random_sample=getattr(args, "random_sample", None),
        )
    except ScreeningError as exc:
        return emit_result(
            cmd,
            ok=False,
            exit_code=exc.exit_code,
            as_json=as_json,
            workspace_id=cfg.workspace_id,
            locale=cfg.locale,
            errors=[CliMessage(code=exc.code, message=str(exc), details=exc.details)],
        )

    return emit_result(
        cmd,
        ok=True,
        exit_code=ExitCode.OK,
        as_json=as_json,
        workspace_id=cfg.workspace_id,
        locale=cfg.locale,
        quiet=quiet,
        data=res,
    )


def handle_screen_record(args: argparse.Namespace) -> int:
    from pydantic import ValidationError

    from research_intel.audit.screening import ScreeningError, record_screening
    from research_intel.core.cli_envelope import emit_result
    from research_intel.core.cli_helpers import (
        dicts_to_cli_messages,
        open_workspace_and_config,
    )
    from research_intel.schemas.common import CliMessage, ExitCode

    cmd = "ri screen record"
    as_json = bool(getattr(args, "json", False))
    quiet = bool(getattr(args, "quiet", False))
    ws, cfg, err = open_workspace_and_config(args, cmd)
    if ws is None or cfg is None:
        return err or int(ExitCode.USAGE_ERROR)

    payload, in_err = _load_dict_input(
        args, cmd, workspace_id=cfg.workspace_id, locale=cfg.locale
    )
    if in_err is not None or payload is None:
        return in_err or int(ExitCode.USAGE_ERROR)

    try:
        res = record_screening(ws, payload)
    except ValidationError as exc:
        return emit_result(
            cmd,
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=cfg.workspace_id,
            locale=cfg.locale,
            errors=[
                CliMessage(
                    code="SCREENING_VOTE_SCHEMA_ERROR",
                    message="ScreeningVotePayload validation failed.",
                    details={"validation_errors": exc.errors(include_url=False)},
                )
            ],
        )
    except ScreeningError as exc:
        return emit_result(
            cmd,
            ok=False,
            exit_code=exc.exit_code,
            as_json=as_json,
            workspace_id=cfg.workspace_id,
            locale=cfg.locale,
            errors=[CliMessage(code=exc.code, message=str(exc), details=exc.details)],
        )

    return emit_result(
        cmd,
        ok=res["ok"],
        exit_code=res["exit_code"],
        as_json=as_json,
        workspace_id=cfg.workspace_id,
        locale=cfg.locale,
        provenance_event_id=res["provenance_event_id"],
        warnings=dicts_to_cli_messages(res["warnings"], default_code="SCREENING_WARNING"),
        quiet=quiet,
        data={k: v for k, v in res.items() if k not in {"ok", "exit_code", "warnings"}},
    )


def handle_screen_resolve(args: argparse.Namespace) -> int:
    from pydantic import ValidationError

    from research_intel.audit.screening import ScreeningError, resolve_screening
    from research_intel.core.cli_envelope import emit_result
    from research_intel.core.cli_helpers import (
        dicts_to_cli_messages,
        open_workspace_and_config,
    )
    from research_intel.schemas.common import CliMessage, ExitCode

    cmd = "ri screen resolve"
    as_json = bool(getattr(args, "json", False))
    quiet = bool(getattr(args, "quiet", False))
    ws, cfg, err = open_workspace_and_config(args, cmd)
    if ws is None or cfg is None:
        return err or int(ExitCode.USAGE_ERROR)

    payload, in_err = _load_dict_input(
        args, cmd, workspace_id=cfg.workspace_id, locale=cfg.locale
    )
    if in_err is not None or payload is None:
        return in_err or int(ExitCode.USAGE_ERROR)

    try:
        res = resolve_screening(ws, payload)
    except ValidationError as exc:
        return emit_result(
            cmd,
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=cfg.workspace_id,
            locale=cfg.locale,
            errors=[
                CliMessage(
                    code="SCREENING_RESOLVE_SCHEMA_ERROR",
                    message="ScreeningResolvePayload validation failed.",
                    details={"validation_errors": exc.errors(include_url=False)},
                )
            ],
        )
    except ScreeningError as exc:
        return emit_result(
            cmd,
            ok=False,
            exit_code=exc.exit_code,
            as_json=as_json,
            workspace_id=cfg.workspace_id,
            locale=cfg.locale,
            errors=[CliMessage(code=exc.code, message=str(exc), details=exc.details)],
        )

    return emit_result(
        cmd,
        ok=res["ok"],
        exit_code=res["exit_code"],
        as_json=as_json,
        workspace_id=cfg.workspace_id,
        locale=cfg.locale,
        provenance_event_id=res["provenance_event_id"],
        warnings=dicts_to_cli_messages(res["warnings"], default_code="SCREENING_WARNING"),
        quiet=quiet,
        data={k: v for k, v in res.items() if k not in {"ok", "exit_code", "warnings"}},
    )


def handle_screen_stats(args: argparse.Namespace) -> int:
    from research_intel.audit.screening import ScreeningError, screening_stats
    from research_intel.core.cli_envelope import emit_result
    from research_intel.core.cli_helpers import (
        dicts_to_cli_messages,
        open_workspace_and_config,
    )
    from research_intel.schemas.common import CliMessage, ExitCode

    cmd = "ri screen stats"
    as_json = bool(getattr(args, "json", False))
    quiet = bool(getattr(args, "quiet", False))
    ws, cfg, err = open_workspace_and_config(args, cmd)
    if ws is None or cfg is None:
        return err or int(ExitCode.USAGE_ERROR)

    try:
        res = screening_stats(
            ws,
            stage=getattr(args, "stage", None),
            target_recall=float(getattr(args, "target_recall", 0.95)),
        )
    except ScreeningError as exc:
        return emit_result(
            cmd,
            ok=False,
            exit_code=exc.exit_code,
            as_json=as_json,
            workspace_id=cfg.workspace_id,
            locale=cfg.locale,
            errors=[CliMessage(code=exc.code, message=str(exc), details=exc.details)],
        )

    return emit_result(
        cmd,
        ok=True,
        exit_code=ExitCode.OK,
        as_json=as_json,
        workspace_id=cfg.workspace_id,
        locale=cfg.locale,
        warnings=dicts_to_cli_messages(res["warnings"], default_code="SCREENING_WARNING"),
        quiet=quiet,
        data={k: v for k, v in res.items() if k != "warnings"},
    )


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Register ``ri screen init-rubric|prepare|record|resolve|stats``."""
    p_screen = subparsers.add_parser(
        "screen",
        parents=[GLOBAL_PARENT_PARSER],
        help="Run PRISMA 2020 isolated dual-screener workflows and agreement statistics.",
    )

    def _missing_screen_subcommand(args: argparse.Namespace) -> int:
        from research_intel.core.cli_helpers import make_missing_subcommand_handler

        return make_missing_subcommand_handler(
            p_screen,
            "ri screen",
            valid_subcommands=("init-rubric", "prepare", "record", "resolve", "stats"),
        )(args)

    p_screen.set_defaults(handler=_missing_screen_subcommand)
    sub = p_screen.add_subparsers(dest="screen_action", metavar="<subcommand>")

    p_init = sub.add_parser(
        "init-rubric",
        parents=[GLOBAL_PARENT_PARSER],
        help="Validate and persist a PICO/SPIDER screening rubric (sources/screening_rubric.json).",
    )
    p_init.add_argument("--input", default=None, help="UTF-8 JSON/YAML rubric file.")
    p_init.add_argument("--stdin", action="store_true", help="Read rubric JSON/YAML from stdin.")
    p_init.set_defaults(handler=handle_screen_init_rubric)

    p_prep = sub.add_parser(
        "prepare",
        parents=[GLOBAL_PARENT_PARSER],
        help="Prepare an isolated SHA-256 screening packet in .research/screening/.",
    )
    p_prep.add_argument(
        "--stage",
        required=True,
        choices=["title_abstract", "full_text"],
        help="Screening stage.",
    )
    p_prep.add_argument(
        "--slot",
        required=True,
        choices=["a", "b"],
        help="Independent screener slot (a=high sensitivity, b=strict criteria).",
    )
    p_prep.add_argument(
        "--batch-size",
        type=int,
        default=None,
        help="Maximum number of sources to include in this packet.",
    )
    p_prep.add_argument(
        "--auto-advance-uncertain",
        action="store_true",
        help="Advance unresolved title_abstract conflicts/uncertain records into full_text.",
    )
    p_prep.add_argument(
        "--prioritize",
        action="store_true",
        help="Rank candidates with leak-free active learning trained only on finalized consensus.",
    )
    p_prep.add_argument(
        "--ranker",
        choices=["auto", "cnb", "logreg", "rubric"],
        default="auto",
        help="Active-learning ranker used with --prioritize (default: auto SAFE Phase 1->2->3).",
    )
    p_prep.add_argument(
        "--random-sample",
        type=int,
        default=None,
        metavar="K",
        help=(
            "Draw K deterministic uniform-random calibration records (slot-invariant) for "
            "unbiased prevalence estimation."
        ),
    )
    p_prep.set_defaults(handler=handle_screen_prepare)

    p_rec = sub.add_parser(
        "record",
        parents=[GLOBAL_PARENT_PARSER],
        help="Validate and record isolated slot votes into sources/screening.jsonl.",
    )
    p_rec.add_argument("--input", default=None, help="UTF-8 JSON/YAML vote payload file.")
    p_rec.add_argument("--stdin", action="store_true", help="Read vote payload from stdin.")
    p_rec.set_defaults(handler=handle_screen_record)

    p_res = sub.add_parser(
        "resolve",
        parents=[GLOBAL_PARENT_PARSER],
        help="Record mandatory human tie-break resolutions and sync catalog lifecycle status.",
    )
    p_res.add_argument("--input", default=None, help="UTF-8 JSON/YAML resolution payload file.")
    p_res.add_argument("--stdin", action="store_true", help="Read resolution payload from stdin.")
    p_res.set_defaults(handler=handle_screen_resolve)

    p_stats = sub.add_parser(
        "stats",
        parents=[GLOBAL_PARENT_PARSER],
        help="Compute screening progress, kappa/PABAK/Gwet's AC1, and SAFE stopping telemetry.",
    )
    p_stats.add_argument(
        "--stage",
        choices=["title_abstract", "full_text"],
        default=None,
        help="Optional single stage filter (defaults to both stages).",
    )
    p_stats.add_argument(
        "--target-recall",
        type=float,
        default=0.95,
        help="Target recall in (0, 1) for hypergeometric stopping telemetry (default: 0.95).",
    )
    p_stats.set_defaults(handler=handle_screen_stats)


__all__ = ["register"]
