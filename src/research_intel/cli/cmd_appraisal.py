"""CLI command group ``ri appraisal`` for RoB 2, ROBINS-I v2, QUADAS-2, GRADE & plots."""

from __future__ import annotations

import argparse
import os
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from research_intel.cli.app import GLOBAL_PARENT_PARSER

if TYPE_CHECKING:
    from research_intel.schemas.appraisal import AppraisalTool
    from research_intel.schemas.common import Locale

_TOOL_CHOICES: tuple[str, ...] = ("rob2", "robins_i_v2", "quadas2")


def _validate_output_file_path(raw_path: str) -> Path:
    """Validate an explicit output file path against parent traversal, POSIX backslash, and NUL."""
    from research_intel.core.security import PathEscapeError, is_windows_reserved_name

    cleaned = str(raw_path).strip()
    if not cleaned or "\x00" in cleaned:
        raise PathEscapeError("Output path must not be empty or contain NUL bytes.")
    normalized_posix = cleaned.replace("\\", "/")
    if ".." in Path(normalized_posix).parts:
        raise PathEscapeError(f"Parent traversal ('..') is forbidden in output path: {raw_path!r}")
    if os.name != "nt" and "\\" in cleaned:
        raise PathEscapeError(
            f"Backslash separators are forbidden on POSIX in output path: {raw_path!r}"
        )
    target = Path(cleaned)
    if is_windows_reserved_name(target.name):
        raise PathEscapeError(f"Windows reserved filename is forbidden: {raw_path!r}")
    return target.resolve()


def _load_structured_payload(
    args: argparse.Namespace,
    command: str,
    *,
    workspace_id: str | None,
    locale: Locale | None,
) -> tuple[Any | None, int | None]:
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
                    remediation=(
                        "Provide a UTF-8 JSON/YAML payload via '--input FILE' or '--stdin'."
                    ),
                )
            ],
        )
        return None, code
    return payload, None


def _resolve_locale(
    args: argparse.Namespace, fallback: Locale | None, payload_locale: Any = None
) -> Locale:
    raw = getattr(args, "locale", None) or payload_locale or fallback or "en"
    return "tr" if str(raw).strip().lower().startswith("tr") else "en"


def handle_appraisal_record(args: argparse.Namespace) -> int:
    from pydantic import ValidationError

    from research_intel.audit.appraisal import (
        AppraisalBlockedError,
        AppraisalError,
        record_appraisal,
    )
    from research_intel.core.cli_envelope import emit_result
    from research_intel.core.cli_helpers import open_workspace_and_config
    from research_intel.schemas.common import CliMessage, ExitCode

    cmd = "ri appraisal record"
    as_json = bool(getattr(args, "json", False))
    quiet = bool(getattr(args, "quiet", False))
    ws, cfg, err = open_workspace_and_config(args, cmd)
    if ws is None or cfg is None:
        return err or int(ExitCode.USAGE_ERROR)

    payload, in_err = _load_structured_payload(
        args, cmd, workspace_id=cfg.workspace_id, locale=cfg.locale
    )
    if in_err is not None or payload is None:
        return in_err or int(ExitCode.USAGE_ERROR)

    items: list[Mapping[str, Any]]
    is_batch = False
    if isinstance(payload, list):
        is_batch = True
        if not payload or not all(isinstance(x, Mapping) for x in payload):
            return emit_result(
                cmd,
                ok=False,
                exit_code=ExitCode.USAGE_ERROR,
                as_json=as_json,
                workspace_id=cfg.workspace_id,
                locale=cfg.locale,
                errors=[
                    CliMessage(
                        code="INVALID_INPUT",
                        message="Batch appraisal payload must be a non-empty list of objects.",
                    )
                ],
            )
        items = list(payload)
    elif (
        isinstance(payload, Mapping)
        and "records" in payload
        and isinstance(payload["records"], list)
    ):
        is_batch = True
        raw_recs = payload["records"]
        if not raw_recs or not all(isinstance(x, Mapping) for x in raw_recs):
            return emit_result(
                cmd,
                ok=False,
                exit_code=ExitCode.USAGE_ERROR,
                as_json=as_json,
                workspace_id=cfg.workspace_id,
                locale=cfg.locale,
                errors=[
                    CliMessage(
                        code="INVALID_INPUT",
                        message="'records' must be a non-empty list of appraisal objects.",
                    )
                ],
            )
        items = list(raw_recs)
    elif isinstance(payload, Mapping):
        items = [payload]
    else:
        return emit_result(
            cmd,
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=cfg.workspace_id,
            locale=cfg.locale,
            errors=[
                CliMessage(
                    code="INVALID_INPUT",
                    message=f"{cmd} payload must be a JSON/YAML object or list of objects.",
                )
            ],
        )

    recorded: list[dict[str, Any]] = []
    warnings: list[CliMessage] = []
    last_prov_id: str | None = None
    ledger_path: str | None = None

    for item in items:
        try:
            res = record_appraisal(ws, item)
        except AppraisalBlockedError as exc:
            return emit_result(
                cmd,
                ok=False,
                exit_code=exc.exit_code,
                as_json=as_json,
                workspace_id=cfg.workspace_id,
                locale=cfg.locale,
                errors=[exc.to_cli_message()],
            )
        except AppraisalError as exc:
            return emit_result(
                cmd,
                ok=False,
                exit_code=exc.exit_code,
                as_json=as_json,
                workspace_id=cfg.workspace_id,
                locale=cfg.locale,
                errors=[exc.to_cli_message()],
            )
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
                        code="APPRAISAL_SCHEMA_ERROR",
                        message="StudyAppraisalRecord validation failed.",
                        details={"validation_errors": exc.errors(include_url=False)},
                    )
                ],
            )
        recorded.append(res["appraisal"])
        last_prov_id = res["provenance_event_id"]
        ledger_path = res["ledger_path"]
        for adv in res.get("advisories", []):
            warnings.append(
                CliMessage(
                    code="APPRAISAL_ADVISORY",
                    message=str(adv),
                    source_id=str(res["appraisal"]["source_id"]),
                )
            )

    data: dict[str, Any] = {
        "recorded_count": len(recorded),
        "ledger_path": ledger_path,
    }
    if is_batch:
        data["appraisals"] = recorded
    else:
        data["appraisal"] = recorded[0]

    human_lines = [
        f"Recorded {len(recorded)} critical appraisal(s) -> {ledger_path}",
        *[
            (
                f"  - {r['appraisal_id']} | {r['source_id']} | {r['tool']} "
                f"| overall={r['overall_judgment']}"
            )
            for r in recorded
        ],
    ]
    return emit_result(
        cmd,
        ok=True,
        exit_code=ExitCode.OK,
        as_json=as_json,
        workspace_id=cfg.workspace_id,
        locale=cfg.locale,
        provenance_event_id=last_prov_id,
        warnings=warnings,
        quiet=quiet,
        human_text="\n".join(human_lines),
        data=data,
    )


def handle_appraisal_list(args: argparse.Namespace) -> int:
    from pydantic import ValidationError

    from research_intel.audit.appraisal import load_appraisals, summarize_appraisals
    from research_intel.core.cli_envelope import emit_result, render_table
    from research_intel.core.cli_helpers import open_workspace_and_config
    from research_intel.schemas.common import CliMessage, ExitCode

    cmd = "ri appraisal list"
    as_json = bool(getattr(args, "json", False))
    quiet = bool(getattr(args, "quiet", False))
    ws, cfg, err = open_workspace_and_config(args, cmd)
    if ws is None or cfg is None:
        return err or int(ExitCode.USAGE_ERROR)

    raw_tool = getattr(args, "tool", None)
    tool = cast("AppraisalTool | None", raw_tool)
    latest_only = not bool(getattr(args, "all_history", False))

    try:
        records = load_appraisals(ws, tool=tool, latest_only=latest_only)
    except (ValueError, ValidationError) as exc:
        return emit_result(
            cmd,
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=cfg.workspace_id,
            locale=cfg.locale,
            errors=[CliMessage(code="APPRAISAL_LEDGER_ERROR", message=str(exc))],
        )

    summary = summarize_appraisals(records, tool=tool)
    dumped = [r.model_dump(mode="json") for r in records]

    human_text: str | None = None
    if not as_json:
        if not records:
            human_text = "No critical appraisals recorded yet in sources/appraisal.jsonl."
        else:
            rows = [
                [
                    r.appraisal_id,
                    r.source_id,
                    r.study_label or r.source_id,
                    r.tool,
                    r.overall_judgment,
                    r.overall_applicability or "—",
                ]
                for r in records
            ]
            table = render_table(
                ["Appraisal ID", "Source ID", "Study", "Tool", "Overall RoB", "Applicability"],
                rows,
            )
            human_text = (
                f"Critical Appraisals ({summary.total_records} record(s), "
                f"{summary.unique_sources} unique source(s)):\n{table}"
            )

    return emit_result(
        cmd,
        ok=True,
        exit_code=ExitCode.OK,
        as_json=as_json,
        workspace_id=cfg.workspace_id,
        locale=cfg.locale,
        quiet=quiet,
        human_text=human_text,
        data={
            "count": len(dumped),
            "tool_filter": tool,
            "latest_only": latest_only,
            "summary": summary.model_dump(mode="json"),
            "appraisals": dumped,
        },
    )


def handle_appraisal_grade(args: argparse.Namespace) -> int:
    from pydantic import ValidationError

    from research_intel.audit.appraisal import (
        AppraisalError,
        evaluate_grade_certainty,
        load_appraisals,
        render_sof_markdown,
    )
    from research_intel.core.cli_envelope import emit_result
    from research_intel.core.cli_helpers import emit_permission_error, open_workspace_and_config
    from research_intel.core.io_utils import write_json, write_text_utf8
    from research_intel.core.provenance import record_event
    from research_intel.core.security import PathEscapeError
    from research_intel.schemas.common import CliMessage, ExitCode

    cmd = "ri appraisal grade"
    as_json = bool(getattr(args, "json", False))
    quiet = bool(getattr(args, "quiet", False))
    ws, cfg, err = open_workspace_and_config(args, cmd, allow_missing=True)
    if err is not None:
        return err

    ws_id = cfg.workspace_id if cfg is not None else None
    ws_locale = cfg.locale if cfg is not None else None

    payload, in_err = _load_structured_payload(args, cmd, workspace_id=ws_id, locale=ws_locale)
    if in_err is not None or payload is None:
        return in_err or int(ExitCode.USAGE_ERROR)

    ws_appraisals = load_appraisals(ws) if ws is not None else []

    raw_outcomes: list[Mapping[str, Any]]
    meta_envelope: Mapping[str, Any] = {}
    is_multi = False
    if isinstance(payload, list):
        is_multi = True
        if not payload or not all(isinstance(x, Mapping) for x in payload):
            return emit_result(
                cmd,
                ok=False,
                exit_code=ExitCode.USAGE_ERROR,
                as_json=as_json,
                workspace_id=ws_id,
                locale=ws_locale,
                errors=[
                    CliMessage(
                        code="INVALID_INPUT",
                        message="GRADE list payload must be a non-empty list of outcome objects.",
                    )
                ],
            )
        raw_outcomes = list(payload)
    elif isinstance(payload, Mapping) and isinstance(payload.get("outcomes"), list):
        is_multi = True
        meta_envelope = payload
        if not payload["outcomes"] or not all(isinstance(x, Mapping) for x in payload["outcomes"]):
            return emit_result(
                cmd,
                ok=False,
                exit_code=ExitCode.USAGE_ERROR,
                as_json=as_json,
                workspace_id=ws_id,
                locale=ws_locale,
                errors=[
                    CliMessage(
                        code="INVALID_INPUT",
                        message="'outcomes' must be a non-empty list of GRADE outcome objects.",
                    )
                ],
            )
        raw_outcomes = list(payload["outcomes"])
    elif isinstance(payload, Mapping):
        meta_envelope = payload
        raw_outcomes = [payload]
    else:
        return emit_result(
            cmd,
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=ws_id,
            locale=ws_locale,
            errors=[
                CliMessage(
                    code="INVALID_INPUT",
                    message=f"{cmd} payload must be a JSON/YAML object or list of outcome objects.",
                )
            ],
        )

    resolved_locale = _resolve_locale(args, ws_locale, meta_envelope.get("locale"))

    evaluated = []
    warnings: list[CliMessage] = []
    for item in raw_outcomes:
        try:
            item_appraisals = (
                item["appraisal_records"]
                if "appraisal_records" in item and item["appraisal_records"] is not None
                else (
                    meta_envelope["appraisal_records"]
                    if "appraisal_records" in meta_envelope
                    and meta_envelope["appraisal_records"] is not None
                    else ws_appraisals
                )
            )
            oc = evaluate_grade_certainty(
                outcome_name=str(item.get("outcome_name") or item.get("outcome") or ""),
                outcome_id=(
                    str(item["outcome_id"]) if item.get("outcome_id") is not None else None
                ),
                study_design=str(item.get("study_design") or "rct"),
                downgrades=item.get("downgrades"),
                upgrades=item.get("upgrades"),
                meta_result=item.get("meta_result"),
                appraisal_records=item_appraisals,
                source_ids=item.get("source_ids"),
                n_studies=item.get("n_studies"),
                n_participants=item.get("n_participants"),
                effect_summary=item.get("effect_summary"),
                ois=item.get("ois"),
                mid=item.get("mid"),
                baseline_confounding_downgrade=item.get("baseline_confounding_downgrade", 0),
                allow_upgrade_with_downgrades=bool(
                    item.get("allow_upgrade_with_downgrades", False)
                ),
                locale=resolved_locale,
            )
        except (AppraisalError, ValidationError, ValueError) as exc:
            msg = (
                exc.to_cli_message()
                if isinstance(exc, AppraisalError)
                else CliMessage(code="GRADE_EVALUATION_ERROR", message=str(exc))
            )
            return emit_result(
                cmd,
                ok=False,
                exit_code=ExitCode.USAGE_ERROR,
                as_json=as_json,
                workspace_id=ws_id,
                locale=resolved_locale,
                errors=[msg],
            )
        evaluated.append(oc)
        for w in oc.warnings:
            warnings.append(CliMessage(code="GRADE_WARNING", message=w))

    sof_md = render_sof_markdown(
        evaluated,
        locale=resolved_locale,
        title=str(meta_envelope["title"]) if meta_envelope.get("title") is not None else None,
        population=(
            str(meta_envelope["population"])
            if meta_envelope.get("population") is not None
            else None
        ),
        intervention=(
            str(meta_envelope["intervention"])
            if meta_envelope.get("intervention") is not None
            else None
        ),
        comparator=(
            str(meta_envelope["comparator"])
            if meta_envelope.get("comparator") is not None
            else None
        ),
    )

    sof_path_str: str | None = None
    raw_sof_out = getattr(args, "sof_out", None)
    if raw_sof_out:
        try:
            sof_target = _validate_output_file_path(raw_sof_out)
            write_text_utf8(sof_target, sof_md)
            sof_path_str = str(sof_target)
        except PathEscapeError as exc:
            return emit_result(
                cmd,
                ok=False,
                exit_code=ExitCode.USAGE_ERROR,
                as_json=as_json,
                workspace_id=ws_id,
                locale=resolved_locale,
                errors=[CliMessage(code="PATH_TRAVERSAL_BLOCKED", message=str(exc))],
            )
        except PermissionError as exc:
            return emit_permission_error(
                cmd,
                exc,
                path=raw_sof_out,
                as_json=as_json,
                workspace_id=ws_id,
                locale=resolved_locale,
            )

    data: dict[str, Any] = {
        "locale": resolved_locale,
        "outcome_count": len(evaluated),
        "outcomes": [o.model_dump(mode="json") for o in evaluated],
        "sof_markdown": sof_md,
        "sof_path": sof_path_str,
    }
    if not is_multi:
        data["outcome"] = data["outcomes"][0]

    out_path_str: str | None = None
    raw_out = getattr(args, "out", None)
    if raw_out:
        try:
            out_target = _validate_output_file_path(raw_out)
            write_json(out_target, data)
            out_path_str = str(out_target)
            data["out_path"] = out_path_str
        except PathEscapeError as exc:
            return emit_result(
                cmd,
                ok=False,
                exit_code=ExitCode.USAGE_ERROR,
                as_json=as_json,
                workspace_id=ws_id,
                locale=resolved_locale,
                errors=[CliMessage(code="PATH_TRAVERSAL_BLOCKED", message=str(exc))],
            )
        except PermissionError as exc:
            return emit_permission_error(
                cmd, exc, path=raw_out, as_json=as_json, workspace_id=ws_id, locale=resolved_locale
            )

    prov_id: str | None = None
    if ws is not None:
        used_sids = list(dict.fromkeys(sid for o in evaluated for sid in o.source_ids))
        prov = record_event(
            ws,
            activity_type="appraisal_audit",
            tool_name=cmd,
            used_entity_ids=used_sids,
            generated_entity_ids=[o.outcome_id for o in evaluated],
            human_verified=False,
            summary_note=(
                f"Evaluated GRADE certainty for {len(evaluated)} outcome(s) "
                f"(locale={resolved_locale})."
            ),
        )
        prov_id = prov.prov_id

    return emit_result(
        cmd,
        ok=True,
        exit_code=ExitCode.OK,
        as_json=as_json,
        workspace_id=ws_id,
        locale=resolved_locale,
        provenance_event_id=prov_id,
        warnings=warnings,
        quiet=quiet,
        human_text=sof_md.rstrip("\n"),
        data=data,
    )


def handle_appraisal_plot(args: argparse.Namespace) -> int:
    from pydantic import ValidationError

    from research_intel.audit.appraisal import build_study_appraisal, load_appraisals
    from research_intel.core.cli_envelope import emit_result
    from research_intel.core.cli_helpers import emit_permission_error, open_workspace_and_config
    from research_intel.core.provenance import record_event
    from research_intel.core.security import PathEscapeError
    from research_intel.export.appraisal_plots import (
        render_rob_summary_bar,
        render_rob_traffic_light,
    )
    from research_intel.schemas.common import CliMessage, ExitCode

    cmd = "ri appraisal plot"
    as_json = bool(getattr(args, "json", False))
    quiet = bool(getattr(args, "quiet", False))

    tl_out = getattr(args, "traffic_light_out", None)
    sum_out = getattr(args, "summary_out", None)
    has_input = getattr(args, "input", None) is not None or bool(getattr(args, "stdin", False))

    ws, cfg, err = open_workspace_and_config(args, cmd, allow_missing=has_input)
    if err is not None:
        return err

    ws_id = cfg.workspace_id if cfg is not None else None
    ws_locale = cfg.locale if cfg is not None else None
    resolved_locale = _resolve_locale(args, ws_locale)

    if not tl_out and not sum_out:
        return emit_result(
            cmd,
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=ws_id,
            locale=resolved_locale,
            errors=[
                CliMessage(
                    code="MISSING_PLOT_OUTPUT",
                    message=(
                        "Specify at least one of '--traffic-light-out PATH' or "
                        "'--summary-out PATH'."
                    ),
                    remediation=(
                        "Run e.g. 'ri appraisal plot --traffic-light-out outputs/rob_tl.png "
                        "--summary-out outputs/rob_summary.png'."
                    ),
                )
            ],
        )

    raw_tool = getattr(args, "tool", None)
    tool = cast("AppraisalTool | None", raw_tool)

    if has_input:
        payload, in_err = _load_structured_payload(
            args, cmd, workspace_id=ws_id, locale=resolved_locale
        )
        if in_err is not None or payload is None:
            return in_err or int(ExitCode.USAGE_ERROR)
        raw_list = (
            payload
            if isinstance(payload, list)
            else (
                payload.get("appraisals") or payload.get("records")
                if isinstance(payload, Mapping)
                else None
            )
        )
        if not isinstance(raw_list, list) or not raw_list:
            return emit_result(
                cmd,
                ok=False,
                exit_code=ExitCode.USAGE_ERROR,
                as_json=as_json,
                workspace_id=ws_id,
                locale=resolved_locale,
                errors=[
                    CliMessage(
                        code="INVALID_INPUT",
                        message=(
                            "Plot --input payload must be a non-empty list of appraisal records."
                        ),
                    )
                ],
            )
        try:
            records = [build_study_appraisal(item)[0] for item in raw_list]
        except (ValueError, ValidationError) as exc:
            return emit_result(
                cmd,
                ok=False,
                exit_code=ExitCode.USAGE_ERROR,
                as_json=as_json,
                workspace_id=ws_id,
                locale=resolved_locale,
                errors=[CliMessage(code="INVALID_INPUT", message=str(exc))],
            )
    else:
        if ws is None:
            raise RuntimeError("Workspace must be open when plotting appraisals without --input.")
        records = load_appraisals(ws, tool=tool, latest_only=True)

    title_arg = getattr(args, "title", None)
    data: dict[str, Any] = {"locale": resolved_locale}
    try:
        if tl_out:
            data["traffic_light"] = render_rob_traffic_light(
                records,
                tl_out,
                tool=tool,
                title=title_arg,
                locale=resolved_locale,
            )
        if sum_out:
            data["summary_bar"] = render_rob_summary_bar(
                records,
                sum_out,
                tool=tool,
                title=title_arg,
                locale=resolved_locale,
            )
    except PathEscapeError as exc:
        return emit_result(
            cmd,
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=ws_id,
            locale=resolved_locale,
            errors=[CliMessage(code="PATH_TRAVERSAL_BLOCKED", message=str(exc))],
        )
    except ValueError as exc:
        return emit_result(
            cmd,
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=ws_id,
            locale=resolved_locale,
            errors=[
                CliMessage(
                    code="APPRAISAL_PLOT_ERROR",
                    message=str(exc),
                    remediation=(
                        "Record appraisals first via 'ri appraisal record' and pass '--tool' "
                        "when multiple appraisal instruments exist."
                    ),
                )
            ],
        )
    except PermissionError as exc:
        return emit_permission_error(
            cmd,
            exc,
            path=tl_out or sum_out,
            as_json=as_json,
            workspace_id=ws_id,
            locale=resolved_locale,
        )

    prov_id: str | None = None
    if ws is not None:
        plotted_kinds: list[str] = [k for k in ("traffic_light", "summary_bar") if k in data]
        prov = record_event(
            ws,
            activity_type="appraisal_audit",
            tool_name=cmd,
            used_entity_ids=[r.source_id for r in records],
            generated_entity_ids=plotted_kinds,
            human_verified=False,
            summary_note=(
                f"Rendered RoB plots ({', '.join(plotted_kinds)}) for {len(records)} "
                f"appraisal(s) (locale={resolved_locale})."
            ),
        )
        prov_id = prov.prov_id

    human_lines: list[str] = []
    if "traffic_light" in data:
        human_lines.append(f"Traffic-light plot -> {data['traffic_light']['paths']['png']}")
    if "summary_bar" in data:
        human_lines.append(f"Summary bar plot   -> {data['summary_bar']['paths']['png']}")

    return emit_result(
        cmd,
        ok=True,
        exit_code=ExitCode.OK,
        as_json=as_json,
        workspace_id=ws_id,
        locale=resolved_locale,
        provenance_event_id=prov_id,
        quiet=quiet,
        human_text="\n".join(human_lines),
        data=data,
    )


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Register ``ri appraisal`` subcommands (record, list, grade, plot)."""
    p_app = subparsers.add_parser(
        "appraisal",
        parents=[GLOBAL_PARENT_PARSER],
        help=(
            "Critical appraisal (RoB 2, ROBINS-I v2, QUADAS-2), GRADE certainty, "
            "SoF tables, and Okabe-Ito plots."
        ),
    )
    def _missing_appraisal_subcommand(args: argparse.Namespace) -> int:
        from research_intel.core.cli_helpers import make_missing_subcommand_handler

        return make_missing_subcommand_handler(
            p_app,
            "ri appraisal",
            valid_subcommands=("record", "list", "grade", "plot"),
        )(args)

    p_app.set_defaults(handler=_missing_appraisal_subcommand)
    sub = p_app.add_subparsers(
        dest="appraisal_action",
        metavar="<record|list|grade|plot>",
    )

    p_rec = sub.add_parser(
        "record",
        parents=[GLOBAL_PARENT_PARSER],
        help="Validate and persist study-level RoB 2 / ROBINS-I v2 / QUADAS-2 appraisals.",
    )
    p_rec.add_argument("--input", default=None, help="UTF-8 JSON/YAML input file path (or '-').")
    p_rec.add_argument("--stdin", action="store_true", help="Read UTF-8 JSON/YAML from stdin.")
    p_rec.set_defaults(handler=handle_appraisal_record)

    p_list = sub.add_parser(
        "list",
        parents=[GLOBAL_PARENT_PARSER],
        help="List recorded study appraisals and aggregate judgment summary.",
    )
    p_list.add_argument(
        "--tool",
        default=None,
        choices=_TOOL_CHOICES,
        help="Filter appraisals by instrument (rob2, robins_i_v2, quadas2).",
    )
    p_list.add_argument(
        "--all-history",
        action="store_true",
        help="Include superseded historical ledger entries instead of latest per study/tool.",
    )
    p_list.set_defaults(handler=handle_appraisal_list)

    p_grade = sub.add_parser(
        "grade",
        parents=[GLOBAL_PARENT_PARSER],
        help=(
            "Evaluate GRADE certainty of evidence (with meta/RoB auto-seeding) "
            "& render SoF table."
        ),
    )
    p_grade.add_argument("--input", default=None, help="UTF-8 JSON/YAML GRADE input file (or '-').")
    p_grade.add_argument("--stdin", action="store_true", help="Read UTF-8 JSON/YAML from stdin.")
    p_grade.add_argument(
        "--sof-out",
        default=None,
        metavar="PATH",
        help="Optional output Markdown path for the bilingual GRADE Summary-of-Findings table.",
    )
    p_grade.add_argument(
        "--locale",
        default=None,
        choices=("tr", "en"),
        help="Output locale for SoF table and effect formatting (tr | en).",
    )
    p_grade.add_argument("--out", default=None, help="Optional output JSON file path.")
    p_grade.set_defaults(handler=handle_appraisal_grade)

    p_plot = sub.add_parser(
        "plot",
        parents=[GLOBAL_PARENT_PARSER],
        help="Render Okabe-Ito RoB Traffic-Light and/or Summary Bar 4-file plot bundles.",
    )
    p_plot.add_argument(
        "--traffic-light-out",
        default=None,
        metavar="PATH",
        help="Output path/stem for Okabe-Ito Traffic-Light plot bundle (PNG+SVG+CSV+JSON).",
    )
    p_plot.add_argument(
        "--summary-out",
        default=None,
        metavar="PATH",
        help="Output path/stem for Okabe-Ito Summary Bar plot bundle (PNG+SVG+CSV+JSON).",
    )
    p_plot.add_argument(
        "--tool",
        default=None,
        choices=_TOOL_CHOICES,
        help="Filter appraisals by instrument (required when ledger contains mixed tools).",
    )
    p_plot.add_argument(
        "--locale",
        default=None,
        choices=("tr", "en"),
        help="Plot language and decimal formatting locale (tr | en).",
    )
    p_plot.add_argument(
        "--title",
        default=None,
        help="Optional custom plot title.",
    )
    p_plot.add_argument("--input", default=None, help="Optional JSON/YAML appraisal records file.")
    p_plot.add_argument("--stdin", action="store_true", help="Read appraisal records from stdin.")
    p_plot.set_defaults(handler=handle_appraisal_plot)
