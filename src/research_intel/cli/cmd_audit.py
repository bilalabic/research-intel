"""CLI commands for capability gates, quality audits, privacy scans, and Layer B entailment.

Exposes Wave B zero-collision extension slots:
- ``CHECK_EXTENSION_MODULES``: plugged into ``ri check <subcommand>``
- ``AUDIT_EXTENSION_MODULES``: plugged into ``ri audit <subcommand>``
"""

from __future__ import annotations

import argparse
import importlib
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from research_intel.cli.app import GLOBAL_PARENT_PARSER
from research_intel.core.cli_envelope import (
    emit_result,
    render_gates_table,
    render_kv,
    render_table,
)
from research_intel.core.cli_helpers import (
    make_missing_subcommand_handler,
    open_workspace_and_config,
)
from research_intel.core.io_utils import load_structured_input
from research_intel.core.workspace import Workspace
from research_intel.schemas.common import CapabilityGateId, CliMessage, ExitCode, Locale

# Avoid eager python-docx import from research_intel.audit.privacy at parser build time.
_VALID_PRIVACY_SCOPES: tuple[str, ...] = ("provenance", "outputs", "cache")

# Wave B zero-collision pluggable extension hooks (RT-03).
CHECK_EXTENSION_MODULES: tuple[str, ...] = (
    "research_intel.cli.ext_check_stats",
    "research_intel.cli.ext_check_living",
    "research_intel.cli.ext_check_drift",
)

AUDIT_EXTENSION_MODULES: tuple[str, ...] = (
    "research_intel.cli.ext_audit_citation_context",
)


def _load_extension_subcommands(
    module_names: Sequence[str],
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    global_parent: argparse.ArgumentParser,
) -> None:
    """Load optional Wave B extension modules via ``register_subcommands(...)``."""
    for module_name in module_names:
        try:
            mod = importlib.import_module(module_name)
        except ModuleNotFoundError as exc:
            if exc.name == module_name:
                continue
            raise
        register_fn = getattr(mod, "register_subcommands", None)
        if not callable(register_fn):
            raise RuntimeError(
                f"CLI extension module {module_name!r} must expose callable "
                "register_subcommands(subparsers, global_parent)"
            )
        register_fn(subparsers, global_parent)


def _open_workspace_or_error(
    args: argparse.Namespace,
    command: str,
) -> tuple[Workspace | None, int | None]:
    explicit = getattr(args, "workspace", None)
    try:
        ws = Workspace.open(explicit)
        return ws, None
    except FileNotFoundError as exc:
        code = emit_result(
            command,
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=bool(getattr(args, "json", False)),
            errors=[
                CliMessage(
                    code="WORKSPACE_NOT_FOUND",
                    message=str(exc),
                    remediation="Run 'ri init' or pass '--workspace <dir>'.",
                )
            ],
        )
        return None, code


def _ws_meta(ws: Workspace | None) -> tuple[str | None, Locale | None, dict[str, str] | None]:
    if ws is None:
        return None, None, None
    ws_id: str | None = None
    locale: Locale | None = None
    gates: dict[str, str] | None = None
    try:
        cfg = ws.load_config()
        ws_id = cfg.workspace_id
        locale = cfg.locale
    except Exception:  # noqa: BLE001
        pass
    try:
        gates = ws.load_state().capability_gates.as_status_dict()
    except Exception:  # noqa: BLE001
        pass
    return ws_id, locale, gates


def _parse_gate_args(raw_gates: list[str] | None) -> list[CapabilityGateId]:
    if not raw_gates:
        return list(CapabilityGateId)
    parsed: list[CapabilityGateId] = []
    for item in raw_gates:
        for token in item.split(","):
            cleaned = token.strip()
            if not cleaned:
                continue
            gid = CapabilityGateId(cleaned)
            if gid not in parsed:
                parsed.append(gid)
    return parsed


def _to_cli_messages(items: list[dict[str, Any]], *, default_code: str) -> list[CliMessage]:
    out: list[CliMessage] = []
    for item in items:
        code = str(item.get("code") or item.get("id") or default_code)
        msg = str(item.get("message") or code)
        source_id = item.get("source_id")
        remediation = item.get("remediation")
        details = {
            k: v
            for k, v in item.items()
            if k not in {"code", "message", "source_id", "remediation"} and v is not None
        }
        out.append(
            CliMessage(
                code=code,
                message=msg,
                source_id=str(source_id) if source_id is not None else None,
                remediation=str(remediation) if remediation is not None else None,
                details=details,
            )
        )
    return out


# ---------------------------------------------------------------------------
# Handlers: `ri check ...`
# ---------------------------------------------------------------------------


def handle_check_gates(args: argparse.Namespace) -> int:
    from research_intel.audit.capability_gates import evaluate_gates

    as_json = bool(getattr(args, "json", False))
    quiet = bool(getattr(args, "quiet", False))
    ws, err_code = _open_workspace_or_error(args, "ri check gates")
    if err_code is not None or ws is None:
        return err_code if err_code is not None else int(ExitCode.USAGE_ERROR)

    try:
        gate_ids = _parse_gate_args(getattr(args, "gate", None))
    except ValueError as exc:
        return emit_result(
            "ri check gates",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            errors=[
                CliMessage(
                    code="INVALID_GATE_ID",
                    message=str(exc),
                    remediation="Valid gates: " + ", ".join(g.value for g in CapabilityGateId),
                )
            ],
        )

    rep = evaluate_gates(
        ws,
        gates=gate_ids,
        stage=getattr(args, "stage", None),
        strict=bool(getattr(args, "strict", False)),
        persist=True,
    )

    human_text: str | None = None
    if not as_json:
        status_label = "OK" if rep["ok"] else f"ERROR ({int(rep['exit_code'])})"
        gate_rows = [
            [
                gid,
                str(ginfo.get("status", "-")).upper(),
                ginfo.get("blocking_issues_count", 0),
            ]
            for gid, ginfo in rep["gates"].items()
        ]
        human_text = "\n".join(
            [
                f"[{status_label}] ri check gates ({rep['workspace_id'] or ws.root.name})",
                render_table(
                    ["Gate", "Status", "Blocking Issues"],
                    gate_rows,
                    indent="  ",
                ),
            ]
        )

    return emit_result(
        "ri check gates",
        ok=rep["ok"],
        exit_code=rep["exit_code"],
        as_json=as_json,
        workspace_id=rep["workspace_id"],
        locale=rep["locale"],
        capability_gates=rep["capability_gates"],
        warnings=_to_cli_messages(rep["warnings"], default_code="GATE_WARNING"),
        errors=_to_cli_messages(rep["errors"], default_code="GATE_FAILED"),
        human_text=human_text,
        quiet=quiet,
        data={
            "evaluated_gates": rep["evaluated_gates"],
            "gates": rep["gates"],
            "counters": rep["counters"],
        },
    )


def _resolve_workspace_file(raw: Path, ws: Workspace | None, *, explicit_ws: bool) -> Path:
    """Resolve relative file arguments against ``ws.root`` when ``--workspace`` is specified."""
    if raw.is_absolute():
        return raw
    if ws is not None and explicit_ws:
        ws_cand = ws.root / raw
        if ws_cand.is_file():
            return ws_cand
        if raw.is_file():
            return raw
        return ws_cand
    if raw.is_file():
        return raw
    if ws is not None:
        ws_cand = ws.root / raw
        if ws_cand.is_file():
            return ws_cand
    return raw


def handle_check_writing(args: argparse.Namespace) -> int:
    from research_intel.audit.writing_lint import check_writing

    as_json = bool(getattr(args, "json", False))
    quiet = bool(getattr(args, "quiet", False))
    ws, _cfg, err_code = open_workspace_and_config(
        args, "ri check writing", allow_missing=True
    )
    if err_code is not None:
        return err_code

    md_path = _resolve_workspace_file(
        args.md, ws, explicit_ws=getattr(args, "workspace", None) is not None
    )
    try:
        rep = check_writing(
            md_path,
            lang=getattr(args, "lang", None),
            workspace=ws,
            strict=bool(getattr(args, "strict", False)),
        )
    except (FileNotFoundError, ValueError) as exc:
        return emit_result(
            "ri check writing",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            errors=[
                CliMessage(
                    code="WRITING_LINT_ERROR",
                    message=str(exc),
                    remediation="Verify the Markdown file path and '--lang tr|en' option.",
                )
            ],
        )

    ws_id, _, gates = _ws_meta(ws)
    ok = bool(rep["ok"])
    exit_code = ExitCode.OK if ok else ExitCode.GATE_BLOCKED
    warnings_msgs = _to_cli_messages(rep["warnings"], default_code="WRITING_WARNING")
    errors_msgs = (
        [
            CliMessage(
                code="WRITING_LINT_STRICT_FAILED",
                message=(
                    f"Writing lint failed in --strict mode with "
                    f"{rep['warning_count']} warning(s)."
                ),
                remediation=(
                    "Address the reported writing warnings or omit '--strict' during drafting."
                ),
            )
        ]
        if not ok
        else []
    )
    return emit_result(
        "ri check writing",
        ok=ok,
        exit_code=exit_code,
        as_json=as_json,
        workspace_id=ws_id,
        locale=rep["locale"],
        capability_gates=gates,
        warnings=warnings_msgs,
        errors=errors_msgs,
        quiet=quiet,
        data=rep,
    )


def handle_check_consistency(args: argparse.Namespace) -> int:
    from research_intel.audit.consistency import check_consistency

    as_json = bool(getattr(args, "json", False))
    quiet = bool(getattr(args, "quiet", False))
    ws, err_code = _open_workspace_or_error(args, "ri check consistency")
    if err_code is not None or ws is None:
        return err_code if err_code is not None else int(ExitCode.USAGE_ERROR)

    ws_id, locale, gates = _ws_meta(ws)
    try:
        rep = check_consistency(ws, docs=getattr(args, "docs", None))
    except (FileNotFoundError, ValueError) as exc:
        return emit_result(
            "ri check consistency",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=ws_id,
            locale=locale,
            capability_gates=gates,
            errors=[
                CliMessage(
                    code="CONSISTENCY_INPUT_ERROR",
                    message=str(exc),
                    remediation="Verify '--docs' paths exist inside the workspace.",
                )
            ],
        )

    ok = bool(rep["ok"])
    return emit_result(
        "ri check consistency",
        ok=ok,
        exit_code=ExitCode.OK if ok else ExitCode.GATE_BLOCKED,
        as_json=as_json,
        workspace_id=ws_id,
        locale=locale,
        capability_gates=gates,
        warnings=_to_cli_messages(rep["warnings"], default_code="CONSISTENCY_WARNING"),
        errors=_to_cli_messages(rep["problems"], default_code="CONSISTENCY_PROBLEM"),
        quiet=quiet,
        data=rep,
    )


def handle_check_report(args: argparse.Namespace) -> int:
    from research_intel.audit.docx_audit import check_docx_report

    as_json = bool(getattr(args, "json", False))
    quiet = bool(getattr(args, "quiet", False))
    ws, _cfg, err_code = open_workspace_and_config(
        args, "ri check report", allow_missing=True
    )
    if err_code is not None:
        return err_code

    ws_id, locale, gates = _ws_meta(ws)
    docx_path = _resolve_workspace_file(
        args.docx, ws, explicit_ws=getattr(args, "workspace", None) is not None
    )
    try:
        rep = check_docx_report(
            docx_path,
            draft=bool(getattr(args, "draft", False)),
            workspace=ws,
        )
    except (FileNotFoundError, ValueError) as exc:
        return emit_result(
            "ri check report",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=ws_id,
            locale=locale,
            capability_gates=gates,
            errors=[
                CliMessage(
                    code="DOCX_AUDIT_ERROR",
                    message=str(exc),
                    remediation="Verify the DOCX file path is valid and readable.",
                )
            ],
        )

    ok = bool(rep["ok"])
    return emit_result(
        "ri check report",
        ok=ok,
        exit_code=ExitCode.OK if ok else ExitCode.GATE_BLOCKED,
        as_json=as_json,
        workspace_id=ws_id,
        locale=locale,
        capability_gates=gates,
        warnings=_to_cli_messages(rep["warnings"], default_code="DOCX_WARNING"),
        errors=_to_cli_messages(rep["problems"], default_code="DOCX_PROBLEM"),
        quiet=quiet,
        data=rep,
    )


def handle_check_privacy(args: argparse.Namespace) -> int:
    from research_intel.audit.privacy import scan_workspace_privacy

    as_json = bool(getattr(args, "json", False))
    quiet = bool(getattr(args, "quiet", False))
    ws, err_code = _open_workspace_or_error(args, "ri check privacy")
    if err_code is not None or ws is None:
        return err_code if err_code is not None else int(ExitCode.USAGE_ERROR)

    ws_id, locale, gates = _ws_meta(ws)
    scopes = getattr(args, "scope", None) or None
    rep = scan_workspace_privacy(ws, scopes=scopes)
    ok = bool(rep["ok"])
    return emit_result(
        "ri check privacy",
        ok=ok,
        exit_code=ExitCode.OK if ok else ExitCode.GATE_BLOCKED,
        as_json=as_json,
        workspace_id=ws_id,
        locale=locale,
        capability_gates=gates,
        warnings=_to_cli_messages(rep["warnings"], default_code="PRIVACY_WARNING"),
        errors=_to_cli_messages(rep["errors"], default_code="PRIVACY_VIOLATION"),
        quiet=quiet,
        data=rep,
    )


def handle_check_all(args: argparse.Namespace) -> int:
    from research_intel.audit.capability_gates import evaluate_gates
    from research_intel.audit.consistency import check_consistency
    from research_intel.audit.privacy import scan_workspace_privacy
    from research_intel.audit.writing_lint import check_writing, is_generated_report

    as_json = bool(getattr(args, "json", False))
    quiet = bool(getattr(args, "quiet", False))
    ws, err_code = _open_workspace_or_error(args, "ri check all")
    if err_code is not None or ws is None:
        return err_code if err_code is not None else int(ExitCode.USAGE_ERROR)

    strict = bool(getattr(args, "strict", False))
    stage = getattr(args, "stage", None)

    gates_rep = evaluate_gates(ws, stage=stage, strict=strict, persist=True)
    privacy_rep = scan_workspace_privacy(ws)
    consistency_rep = check_consistency(ws)

    writing_reports: list[dict[str, Any]] = []
    if ws.outputs_dir.is_dir():
        for md_path in sorted(ws.outputs_dir.rglob("*.md")):
            if is_generated_report(md_path):
                continue
            writing_reports.append(check_writing(md_path, workspace=ws, strict=strict))

    warnings_list: list[CliMessage] = []
    errors_list: list[CliMessage] = []

    warnings_list.extend(_to_cli_messages(gates_rep["warnings"], default_code="GATE_WARNING"))
    errors_list.extend(_to_cli_messages(gates_rep["errors"], default_code="GATE_FAILED"))

    seen_errors = {e.message for e in errors_list}
    for item in _to_cli_messages(privacy_rep["errors"], default_code="PRIVACY_VIOLATION"):
        if item.message not in seen_errors:
            errors_list.append(item)
            seen_errors.add(item.message)
    warnings_list.extend(_to_cli_messages(privacy_rep["warnings"], default_code="PRIVACY_WARNING"))

    for item in _to_cli_messages(consistency_rep["problems"], default_code="CONSISTENCY_PROBLEM"):
        if item.message not in seen_errors:
            errors_list.append(item)
            seen_errors.add(item.message)
    warnings_list.extend(
        _to_cli_messages(consistency_rep["warnings"], default_code="CONSISTENCY_WARNING")
    )

    writing_ok = True
    for wrep in writing_reports:
        warnings_list.extend(_to_cli_messages(wrep["warnings"], default_code="WRITING_WARNING"))
        if strict and not wrep["ok"]:
            writing_ok = False
            errors_list.append(
                CliMessage(
                    code="WRITING_LINT_STRICT_FAILED",
                    message=(
                        f"Writing lint failed in --strict mode for '{wrep['file']}' "
                        f"({wrep['warning_count']} warning(s))."
                    ),
                    remediation="Review and fix writing lint warnings in the draft Markdown file.",
                )
            )

    all_ok = (
        bool(gates_rep["ok"])
        and bool(privacy_rep["ok"])
        and bool(consistency_rep["ok"])
        and writing_ok
    )

    human_text: str | None = None
    if not as_json:
        status_label = "OK" if all_ok else f"ERROR ({int(ExitCode.GATE_BLOCKED)})"
        human_text = "\n".join(
            [
                f"[{status_label}] ri check all ({gates_rep['workspace_id'] or ws.root.name})",
                "  Capability Gates:",
                render_gates_table(gates_rep["capability_gates"], indent="    "),
                "  Audit Summary:",
                render_kv(
                    [
                        (
                            "privacy",
                            f"{'PASS' if privacy_rep['ok'] else 'FAIL'} "
                            f"({privacy_rep['scanned_files']} files)",
                        ),
                        (
                            "consistency",
                            f"{'PASS' if consistency_rep['ok'] else 'FAIL'} "
                            f"({consistency_rep['docs_checked']} docs, "
                            f"{len(consistency_rep['synthetic_leaks'])} synthetic leaks)",
                        ),
                        (
                            "writing",
                            f"{'PASS' if writing_ok else 'FAIL'} ({len(writing_reports)} docs)",
                        ),
                    ],
                    indent="    ",
                ),
            ]
        )

    return emit_result(
        "ri check all",
        ok=all_ok,
        exit_code=ExitCode.OK if all_ok else ExitCode.GATE_BLOCKED,
        as_json=as_json,
        workspace_id=gates_rep["workspace_id"],
        locale=gates_rep["locale"],
        capability_gates=gates_rep["capability_gates"],
        warnings=warnings_list,
        errors=errors_list,
        human_text=human_text,
        quiet=quiet,
        data={
            "gates": gates_rep["gates"],
            "counters": gates_rep["counters"],
            "privacy": {
                "ok": privacy_rep["ok"],
                "scanned_files": privacy_rep["scanned_files"],
                "scopes": privacy_rep["scopes"],
            },
            "consistency": {
                "ok": consistency_rep["ok"],
                "docs_checked": consistency_rep["docs_checked"],
                "synthetic_leaks_count": len(consistency_rep["synthetic_leaks"]),
            },
            "writing_checked": len(writing_reports),
            "writing_ok": writing_ok,
        },
    )


# ---------------------------------------------------------------------------
# Handlers: `ri audit ...`
# ---------------------------------------------------------------------------


def handle_audit_prepare_entailment(args: argparse.Namespace) -> int:
    from research_intel.audit.entailment import EntailmentError, prepare_entailment

    as_json = bool(getattr(args, "json", False))
    quiet = bool(getattr(args, "quiet", False))
    ws, err_code = _open_workspace_or_error(args, "ri audit prepare-entailment")
    if err_code is not None or ws is None:
        return err_code if err_code is not None else int(ExitCode.USAGE_ERROR)

    ws_id, locale, gates = _ws_meta(ws)
    try:
        res = prepare_entailment(
            ws,
            claim_ids=getattr(args, "claims", None),
            batch_size=getattr(args, "batch_size", None),
            include_audited=bool(getattr(args, "include_audited", False)),
        )
    except EntailmentError as exc:
        return emit_result(
            "ri audit prepare-entailment",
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
                    remediation="Ensure claims exist in knowledge/claims.jsonl and try again.",
                    details=exc.details,
                )
            ],
        )
    except (ValidationError, ValueError) as exc:
        return emit_result(
            "ri audit prepare-entailment",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=ws_id,
            locale=locale,
            capability_gates=gates,
            errors=[CliMessage(code="PREPARE_ENTAILMENT_ERROR", message=str(exc))],
        )

    return emit_result(
        "ri audit prepare-entailment",
        ok=True,
        exit_code=ExitCode.OK,
        as_json=as_json,
        workspace_id=ws_id,
        locale=locale,
        capability_gates=gates,
        quiet=quiet,
        data={
            "batch_id": res["batch_id"],
            "batch_sha256": res["batch_sha256"],
            "rubric_version": res["rubric_version"],
            "packet_path": res["packet_path"],
            "item_count": res["item_count"],
            "claim_ids": res["claim_ids"],
        },
    )


def handle_audit_record_entailment(args: argparse.Namespace) -> int:
    from research_intel.audit.entailment import EntailmentError, record_entailment

    as_json = bool(getattr(args, "json", False))
    quiet = bool(getattr(args, "quiet", False))
    ws, err_code = _open_workspace_or_error(args, "ri audit record-entailment")
    if err_code is not None or ws is None:
        return err_code if err_code is not None else int(ExitCode.USAGE_ERROR)

    ws_id, locale, gates = _ws_meta(ws)
    try:
        payload = load_structured_input(
            getattr(args, "input", None),
            bool(getattr(args, "stdin", False)),
        )
    except (FileNotFoundError, ValueError) as exc:
        return emit_result(
            "ri audit record-entailment",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=ws_id,
            locale=locale,
            capability_gates=gates,
            errors=[
                CliMessage(
                    code="INVALID_INPUT",
                    message=str(exc),
                    remediation="Pass the verdict JSON via '--input <file.json>' or '--stdin'.",
                )
            ],
        )

    if not isinstance(payload, dict):
        return emit_result(
            "ri audit record-entailment",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=ws_id,
            locale=locale,
            capability_gates=gates,
            errors=[
                CliMessage(
                    code="INVALID_INPUT",
                    message="Entailment result payload must be a JSON object.",
                )
            ],
        )

    compare_payload: dict[str, Any] | None = None
    compare_input = getattr(args, "compare_input", None)
    if compare_input is not None:
        try:
            loaded_cmp = load_structured_input(compare_input, False)
        except (FileNotFoundError, ValueError) as exc:
            return emit_result(
                "ri audit record-entailment",
                ok=False,
                exit_code=ExitCode.USAGE_ERROR,
                as_json=as_json,
                workspace_id=ws_id,
                locale=locale,
                capability_gates=gates,
                errors=[
                    CliMessage(
                        code="INVALID_INPUT",
                        message=str(exc),
                        remediation=(
                            "Pass a valid second-pass verdict JSON via '--compare-input FILE'."
                        ),
                    )
                ],
            )
        if not isinstance(loaded_cmp, dict):
            return emit_result(
                "ri audit record-entailment",
                ok=False,
                exit_code=ExitCode.USAGE_ERROR,
                as_json=as_json,
                workspace_id=ws_id,
                locale=locale,
                capability_gates=gates,
                errors=[
                    CliMessage(
                        code="INVALID_INPUT",
                        message="Compare entailment payload must be a JSON object.",
                    )
                ],
            )
        compare_payload = loaded_cmp

    try:
        res = record_entailment(
            ws,
            payload,
            compare_payload=compare_payload,
            strict=bool(getattr(args, "strict", False)),
        )
    except ValidationError as exc:
        return emit_result(
            "ri audit record-entailment",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=ws_id,
            locale=locale,
            capability_gates=gates,
            errors=[
                CliMessage(
                    code="ENTAILMENT_SCHEMA_ERROR",
                    message="EntailmentResultPayload validation failed.",
                    remediation=(
                        "Verify batch_id, batch_sha256, verifier_model, and decisions fields."
                    ),
                    details={"validation_errors": exc.errors(include_url=False)},
                )
            ],
        )
    except EntailmentError as exc:
        return emit_result(
            "ri audit record-entailment",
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
                    remediation="Re-run 'ri audit prepare-entailment' if the packet changed.",
                    details=exc.details,
                )
            ],
        )

    errors_msgs = [
        CliMessage(
            code=f"ENTAILMENT_{blk['verdict']}",
            message=(
                f"Claim '{blk['claim_id']}' received blocking verdict '{blk['verdict']}': "
                f"{blk['rationale']}"
            ),
            remediation="Revise or weaken the claim statement and re-run entailment verification.",
            details={"claim_id": blk["claim_id"], "overreach_flags": blk["overreach_flags"]},
        )
        for blk in res["blocking_claims"]
    ]
    return emit_result(
        "ri audit record-entailment",
        ok=res["ok"],
        exit_code=res["exit_code"],
        as_json=as_json,
        workspace_id=ws_id,
        locale=locale,
        capability_gates=gates,
        provenance_event_id=res["provenance_event_id"],
        errors=errors_msgs,
        quiet=quiet,
        data={
            "batch_id": res["batch_id"],
            "batch_sha256": res["batch_sha256"],
            "verifier_model": res["verifier_model"],
            "strict": res["strict"],
            "dual_pass_compared": res["dual_pass_compared"],
            "updated_claims": res["updated_claims"],
            "verdict_counts": res["verdict_counts"],
            "blocking_claims": res["blocking_claims"],
            "verdict_path": res["verdict_path"],
        },
    )


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Register ``check`` and ``audit`` command groups plus Wave B extension hooks."""
    # --- `ri check` ---------------------------------------------------------
    p_check = subparsers.add_parser(
        "check",
        parents=[GLOBAL_PARENT_PARSER],
        help="Run deterministic gates, writing lint, consistency, report, and privacy checks.",
    )
    p_check.set_defaults(
        handler=make_missing_subcommand_handler(
            p_check,
            "ri check",
            valid_subcommands=("gates", "writing", "consistency", "report", "privacy", "all"),
        )
    )
    check_sub = p_check.add_subparsers(dest="check_action", metavar="<subcommand>")

    p_gates = check_sub.add_parser(
        "gates",
        aliases=["gate"],
        parents=[GLOBAL_PARENT_PARSER],
        help="Evaluate non-linear core capability gates (CG1..CG5) and persist state.",
    )
    p_gates.add_argument(
        "--gate",
        action="append",
        default=None,
        metavar="GATE_ID",
        help="Specific capability gate ID (repeatable or comma-separated).",
    )
    p_gates.add_argument("--stage", default=None, help="Optional Domain Pack stage for CG5.")
    p_gates.add_argument("--strict", action="store_true", help="Enable strict gate checks.")
    p_gates.set_defaults(handler=handle_check_gates)

    p_writing = check_sub.add_parser(
        "writing",
        parents=[GLOBAL_PARENT_PARSER],
        help="Run locale-parameterized academic writing lint (tr|en) on a Markdown file.",
    )
    p_writing.add_argument("md", type=Path, help="Path to Markdown manuscript or draft.")
    p_writing.add_argument(
        "--lang",
        "--locale",
        dest="lang",
        choices=["tr", "en"],
        default=None,
        help="Override writing lint locale (defaults to workspace.json:locale).",
    )
    p_writing.add_argument(
        "--strict",
        action="store_true",
        help="Fail with exit code 4 if any writing warnings are found.",
    )
    p_writing.set_defaults(handler=handle_check_writing)

    p_consistency = check_sub.add_parser(
        "consistency",
        parents=[GLOBAL_PARENT_PARSER],
        help="Run cross-doc semantic consistency, citation-vs-catalog, and synthetic-leak checks.",
    )
    p_consistency.add_argument(
        "--docs",
        nargs="+",
        default=None,
        metavar="FILE",
        help="Explicit Markdown document path(s) to compare.",
    )
    p_consistency.set_defaults(handler=handle_check_consistency)

    p_report = check_sub.add_parser(
        "report",
        parents=[GLOBAL_PARENT_PARSER],
        help="Audit a DOCX report for empty sections, placeholders, SEQ fields, and captions.",
    )
    p_report.add_argument("docx", type=Path, help="Path to DOCX report file.")
    p_report.add_argument(
        "--draft",
        action="store_true",
        help="Draft mode: downgrade unreferenced captions/references to warnings.",
    )
    p_report.set_defaults(handler=handle_check_report)

    p_privacy = check_sub.add_parser(
        "privacy",
        parents=[GLOBAL_PARENT_PARSER],
        help="Scan provenance, outputs, and cache for leaked API keys, tokens, emails, or PII.",
    )
    p_privacy.add_argument(
        "--scope",
        action="append",
        choices=list(_VALID_PRIVACY_SCOPES),
        default=None,
        help="Optional scope(s) to scan (default: provenance, outputs, cache).",
    )
    p_privacy.set_defaults(handler=handle_check_privacy)

    p_all = check_sub.add_parser(
        "all",
        parents=[GLOBAL_PARENT_PARSER],
        help="Run all capability gates (CG1..CG5), privacy, consistency, and writing checks.",
    )
    p_all.add_argument("--stage", default=None, help="Optional Domain Pack stage for CG5.")
    p_all.add_argument("--strict", action="store_true", help="Enable strict enforcement.")
    p_all.set_defaults(handler=handle_check_all)

    # Wave B pluggable `ri check` extensions (stats-integrity, living-watch, claim-drift).
    _load_extension_subcommands(CHECK_EXTENSION_MODULES, check_sub, GLOBAL_PARENT_PARSER)

    # --- `ri audit` ---------------------------------------------------------
    p_audit = subparsers.add_parser(
        "audit",
        parents=[GLOBAL_PARENT_PARSER],
        help="Layer B context-isolated entailment bridge (zero LLM calls in Layer 1).",
    )
    p_audit.set_defaults(
        handler=make_missing_subcommand_handler(
            p_audit,
            "ri audit",
            valid_subcommands=("prepare-entailment", "record-entailment"),
        )
    )
    audit_sub = p_audit.add_subparsers(dest="audit_action", metavar="<subcommand>")

    p_prep = audit_sub.add_parser(
        "prepare-entailment",
        parents=[GLOBAL_PARENT_PARSER],
        help="Build a context-isolated entailment batch packet in .research/entailment/.",
    )
    p_prep.add_argument(
        "--claims",
        nargs="+",
        default=None,
        metavar="CLAIM_ID",
        help="Specific claim ID(s) to include in the entailment batch.",
    )
    p_prep.add_argument(
        "--batch-size",
        type=int,
        default=None,
        help="Maximum number of claims to include in this batch.",
    )
    p_prep.add_argument(
        "--include-audited",
        action="store_true",
        help="Include already-audited claims when --claims is omitted.",
    )
    p_prep.set_defaults(handler=handle_audit_prepare_entailment)

    p_rec = audit_sub.add_parser(
        "record-entailment",
        parents=[GLOBAL_PARENT_PARSER],
        help="Validate and record Layer B entailment verdicts via --input FILE or --stdin.",
    )
    p_rec.add_argument("--input", default=None, help="UTF-8 JSON verdict payload file.")
    p_rec.add_argument(
        "--compare-input",
        default=None,
        metavar="FILE",
        help="Optional second-pass UTF-8 JSON verdict payload for dual-pass split detection.",
    )
    p_rec.add_argument(
        "--strict",
        action="store_true",
        help="Escalate PARTIALLY_SUPPORTED verdicts to fail-closed exit code 4.",
    )
    p_rec.add_argument(
        "--stdin",
        action="store_true",
        help="Read UTF-8 JSON verdict payload from stdin.",
    )
    p_rec.set_defaults(handler=handle_audit_record_entailment)

    # Wave B pluggable `ri audit` extensions (prepare-citation-context, record-citation-context).
    _load_extension_subcommands(AUDIT_EXTENSION_MODULES, audit_sub, GLOBAL_PARENT_PARSER)


__all__ = ["AUDIT_EXTENSION_MODULES", "CHECK_EXTENSION_MODULES", "register"]
