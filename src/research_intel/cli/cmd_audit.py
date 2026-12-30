"""CLI commands for capability gates, quality audits, privacy scans, and Layer B entailment.

Exposes Wave B zero-collision extension slots:
- ``CHECK_EXTENSION_MODULES``: plugged into ``ri check <subcommand>``
- ``AUDIT_EXTENSION_MODULES``: plugged into ``ri audit <subcommand>``
"""

from __future__ import annotations

import argparse
import importlib
import time
from collections.abc import Mapping, Sequence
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
    dicts_to_cli_messages,
    extract_workspace_meta,
    make_missing_subcommand_handler,
    open_workspace_and_config,
    try_open_workspace,
)
from research_intel.core.io_utils import load_structured_input
from research_intel.core.workspace import Workspace
from research_intel.schemas.common import CapabilityGateId, CliMessage, ExitCode, Locale

# Avoid eager python-docx import from research_intel.audit.privacy at parser build time.
_VALID_PRIVACY_SCOPES: tuple[str, ...] = ("provenance", "outputs", "cache", "traces")

_CHECK_ALL_SKIPPABLE: tuple[str, ...] = (
    "gates",
    "privacy",
    "consistency",
    "writing",
    "stats-integrity",
    "claim-drift",
    "living-watch",
    "provenance-chain",
)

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
    return try_open_workspace(args, command)


def _ws_meta(ws: Workspace | None) -> tuple[str | None, Locale | None, dict[str, str] | None]:
    return extract_workspace_meta(ws)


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


def _parse_skip_args(raw_skips: list[str] | None) -> set[str]:
    if not raw_skips:
        return set()
    valid = set(_CHECK_ALL_SKIPPABLE)
    skipped: set[str] = set()
    for item in raw_skips:
        for token in item.split(","):
            cleaned = token.strip().lower().replace("_", "-")
            if not cleaned:
                continue
            if cleaned not in valid:
                raise ValueError(
                    f"Unknown --skip check {token!r}; valid checks: "
                    + ", ".join(_CHECK_ALL_SKIPPABLE)
                )
            skipped.add(cleaned)
    return skipped


def _to_cli_messages(
    items: Sequence[Mapping[str, Any] | CliMessage],
    *,
    default_code: str,
) -> list[CliMessage]:
    return dicts_to_cli_messages(items, default_code=default_code)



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


def _timed_ms(start_perf: float) -> float:
    return round(max(0.0, (time.perf_counter() - start_perf) * 1000.0), 3)


def handle_check_all(args: argparse.Namespace) -> int:
    from research_intel.audit.capability_gates import evaluate_gates
    from research_intel.audit.claim_drift import ClaimDriftError, run_claim_drift
    from research_intel.audit.consistency import check_consistency
    from research_intel.audit.living_watch import LivingWatchError, run_living_watch
    from research_intel.audit.privacy import scan_workspace_privacy
    from research_intel.audit.stats_integrity import (
        SEVERITY_ERROR,
        SEVERITY_WARNING,
        run_stats_integrity,
    )
    from research_intel.audit.writing_lint import check_writing, is_generated_report
    from research_intel.core.provenance import verify_provenance_chain

    as_json = bool(getattr(args, "json", False))
    quiet = bool(getattr(args, "quiet", False))
    ws, err_code = _open_workspace_or_error(args, "ri check all")
    if err_code is not None or ws is None:
        return err_code if err_code is not None else int(ExitCode.USAGE_ERROR)

    try:
        skip_set = _parse_skip_args(getattr(args, "skip", None))
    except ValueError as exc:
        ws_id_err, locale_err, gates_err = _ws_meta(ws)
        return emit_result(
            "ri check all",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=ws_id_err,
            locale=locale_err,
            capability_gates=gates_err,
            errors=[
                CliMessage(
                    code="INVALID_SKIP_CHECK",
                    message=str(exc),
                    remediation=(
                        "Valid --skip values: " + ", ".join(_CHECK_ALL_SKIPPABLE) + "."
                    ),
                )
            ],
        )

    strict = bool(getattr(args, "strict", False))
    stage = getattr(args, "stage", None)
    check_durations_ms: dict[str, float] = {}

    # 1. Privacy scan (run ONCE and passed into evaluate_gates -> CG5 to eliminate double-scan).
    privacy_rep: dict[str, Any] | None = None
    if "privacy" not in skip_set:
        t0 = time.perf_counter()
        privacy_rep = scan_workspace_privacy(ws)
        check_durations_ms["privacy"] = _timed_ms(t0)

    # 2. Consistency + synthetic leaks (run ONCE and passed into evaluate_gates -> CG4).
    consistency_rep: dict[str, Any] | None = None
    if "consistency" not in skip_set:
        t0 = time.perf_counter()
        consistency_rep = check_consistency(ws)
        check_durations_ms["consistency"] = _timed_ms(t0)

    # 3. Capability Gates CG1..CG5 (reusing pre-computed consistency/synthetic/privacy reports;
    #    _eval_cg5 automatically scopes privacy_report to 'provenance' when strict=False per G2).
    gates_rep: dict[str, Any] | None = None
    if "gates" not in skip_set:
        t0 = time.perf_counter()
        gates_rep = evaluate_gates(
            ws,
            stage=stage,
            strict=strict,
            persist=True,
            consistency_report=consistency_rep,
            privacy_report=privacy_rep,
            synthetic_report=(
                consistency_rep.get("synthetic_leaks")
                if consistency_rep is not None
                else None
            ),
        )
        check_durations_ms["gates"] = _timed_ms(t0)

    # 4. Writing lint over non-generated outputs/**/*.md.
    writing_reports: list[dict[str, Any]] = []
    if "writing" not in skip_set:
        t0 = time.perf_counter()
        if ws.outputs_dir.is_dir():
            for md_path in sorted(ws.outputs_dir.rglob("*.md")):
                if is_generated_report(md_path):
                    continue
                writing_reports.append(check_writing(md_path, workspace=ws, strict=strict))
        check_durations_ms["writing"] = _timed_ms(t0)

    # 5. Deterministic MIT stats-integrity (statcheck, GRIM/A-GRIMMER, table sums, claim numbers).
    stats_rep: dict[str, Any] | None = None
    stats_runtime_err: str | None = None
    if "stats-integrity" not in skip_set:
        t0 = time.perf_counter()
        try:
            stats_rep = run_stats_integrity(ws, strict=strict)
        except (ValidationError, ValueError, OSError) as exc:
            stats_runtime_err = str(exc)
        check_durations_ms["stats-integrity"] = _timed_ms(t0)

    # 6. Zero-LLM draft-vs-claim provenance drift audit (read-only, no extra provenance spam).
    drift_rep: dict[str, Any] | None = None
    drift_runtime_err: str | None = None
    if "claim-drift" not in skip_set:
        t0 = time.perf_counter()
        try:
            drift_rep = run_claim_drift(
                ws,
                strict=strict,
                prepare_drift_packet=False,
                record_provenance=False,
            )
        except (ClaimDriftError, ValidationError, ValueError, OSError) as exc:
            drift_runtime_err = str(exc)
        check_durations_ms["claim-drift"] = _timed_ms(t0)

    # 7. Strictly offline 5-hop living-watch surveillance (zero network, no provenance spam).
    living_rep: dict[str, Any] | None = None
    living_runtime_err: str | None = None
    if "living-watch" not in skip_set:
        t0 = time.perf_counter()
        try:
            living_rep = run_living_watch(
                ws,
                strict=strict,
                online=False,
                sync_retractions=False,
                record_provenance=False,
            )
        except (LivingWatchError, ValidationError, ValueError, OSError) as exc:
            living_runtime_err = str(exc)
        check_durations_ms["living-watch"] = _timed_ms(t0)

    # 8. Cryptographic SHA-256 provenance hash-chain verification.
    prov_chain_rep: dict[str, Any] | None = None
    if "provenance-chain" not in skip_set:
        t0 = time.perf_counter()
        prov_chain_rep = verify_provenance_chain(ws)
        check_durations_ms["provenance-chain"] = _timed_ms(t0)

    warnings_list: list[CliMessage] = []
    errors_list: list[CliMessage] = []
    seen_errors: set[str] = set()
    seen_warnings: set[tuple[str, str]] = set()

    def _add_errors(items: Sequence[CliMessage]) -> None:
        for item in items:
            if item.message not in seen_errors:
                errors_list.append(item)
                seen_errors.add(item.message)

    def _add_warnings(items: Sequence[CliMessage]) -> None:
        for item in items:
            key = (item.code, item.message)
            if key not in seen_warnings:
                warnings_list.append(item)
                seen_warnings.add(key)

    if gates_rep is not None:
        _add_warnings(_to_cli_messages(gates_rep["warnings"], default_code="GATE_WARNING"))
        _add_errors(_to_cli_messages(gates_rep["errors"], default_code="GATE_FAILED"))

    if privacy_rep is not None:
        _add_errors(_to_cli_messages(privacy_rep["errors"], default_code="PRIVACY_VIOLATION"))
        _add_warnings(_to_cli_messages(privacy_rep["warnings"], default_code="PRIVACY_WARNING"))

    if consistency_rep is not None:
        _add_errors(
            _to_cli_messages(consistency_rep["problems"], default_code="CONSISTENCY_PROBLEM")
        )
        _add_warnings(
            _to_cli_messages(consistency_rep["warnings"], default_code="CONSISTENCY_WARNING")
        )

    writing_ok = True
    if "writing" not in skip_set:
        for wrep in writing_reports:
            _add_warnings(_to_cli_messages(wrep["warnings"], default_code="WRITING_WARNING"))
            if strict and not wrep["ok"]:
                writing_ok = False
                _add_errors(
                    [
                        CliMessage(
                            code="WRITING_LINT_STRICT_FAILED",
                            message=(
                                f"Writing lint failed in --strict mode for '{wrep['file']}' "
                                f"({wrep['warning_count']} warning(s))."
                            ),
                            remediation=(
                                "Review and fix writing lint warnings in the draft Markdown file."
                            ),
                        )
                    ]
                )

    stats_ok = True
    if "stats-integrity" not in skip_set:
        if stats_runtime_err is not None:
            stats_ok = False
            _add_errors(
                [
                    CliMessage(
                        code="STATS_INTEGRITY_ERROR",
                        message=f"Stats integrity audit failed: {stats_runtime_err}",
                        remediation="Inspect knowledge/claims.jsonl and outputs/**/*.md.",
                    )
                ]
            )
        elif stats_rep is not None:
            stats_ok = bool(stats_rep["ok"])
            s_findings = stats_rep.get("findings") or []
            s_errs = [
                f
                for f in s_findings
                if f.get("severity") == SEVERITY_ERROR
                or (strict and f.get("severity") == SEVERITY_WARNING)
            ]
            s_warns = [
                f
                for f in s_findings
                if not strict and f.get("severity") == SEVERITY_WARNING
            ]
            _add_errors(_to_cli_messages(s_errs, default_code="STATS_INTEGRITY_ERROR"))
            _add_warnings(_to_cli_messages(s_warns, default_code="STATS_INTEGRITY_WARNING"))

    drift_ok = True
    if "claim-drift" not in skip_set:
        if drift_runtime_err is not None:
            drift_ok = False
            _add_errors(
                [
                    CliMessage(
                        code="CLAIM_DRIFT_ERROR",
                        message=f"Claim drift audit failed: {drift_runtime_err}",
                        remediation="Inspect knowledge/claims.jsonl and outputs/**/*.md.",
                    )
                ]
            )
        elif drift_rep is not None:
            drift_ok = bool(drift_rep["ok"])
            _add_errors(_to_cli_messages(drift_rep["errors"], default_code="CLAIM_DRIFT"))
            _add_warnings(_to_cli_messages(drift_rep["warnings"], default_code="CLAIM_DRIFT"))
            if drift_rep.get("strict_failed") and not drift_rep["errors"]:
                _add_errors(
                    [
                        CliMessage(
                            code="CLAIM_DRIFT_STRICT_FAILED",
                            message=(
                                "Claim drift audit failed in --strict mode with "
                                f"{drift_rep['counters']['warnings']} warning(s)."
                            ),
                            remediation=(
                                "Resolve warnings or add justified '<!-- drift-ok: reason -->' "
                                "waivers."
                            ),
                        )
                    ]
                )

    living_ok = True
    if "living-watch" not in skip_set:
        if living_runtime_err is not None:
            living_ok = False
            _add_errors(
                [
                    CliMessage(
                        code="LIVING_WATCH_ERROR",
                        message=f"Living watch audit failed: {living_runtime_err}",
                        remediation=(
                            "Validate sources/catalog.json and "
                            "state/living_watch_snapshot.json."
                        ),
                    )
                ]
            )
        elif living_rep is not None:
            living_ok = bool(living_rep["ok"])
            _add_errors(_to_cli_messages(living_rep["errors"], default_code="LIVING_WATCH"))
            _add_warnings(_to_cli_messages(living_rep["warnings"], default_code="LIVING_WATCH"))

    prov_chain_ok = True
    if prov_chain_rep is not None:
        prov_chain_ok = bool(prov_chain_rep["ok"])
        _add_errors(
            _to_cli_messages(prov_chain_rep["errors"], default_code="PROVENANCE_CHAIN_ERROR")
        )
        _add_warnings(
            _to_cli_messages(prov_chain_rep["warnings"], default_code="PROVENANCE_CHAIN_WARNING")
        )

    gates_ok = bool(gates_rep["ok"]) if gates_rep is not None else True
    privacy_ok = bool(privacy_rep["ok"]) if privacy_rep is not None else True
    consistency_ok = bool(consistency_rep["ok"]) if consistency_rep is not None else True

    all_ok = (
        gates_ok
        and privacy_ok
        and consistency_ok
        and writing_ok
        and stats_ok
        and drift_ok
        and living_ok
        and prov_chain_ok
    )

    if gates_rep is not None:
        ws_id = gates_rep["workspace_id"]
        locale = gates_rep["locale"]
        cap_gates = gates_rep["capability_gates"]
    else:
        ws_id, locale, cap_gates = _ws_meta(ws)

    def _status_str(skipped: bool, ok_flag: bool, detail: str) -> str:
        if skipped:
            return "SKIPPED"
        return f"{'PASS' if ok_flag else 'FAIL'} ({detail})"

    human_text: str | None = None
    if not as_json:
        status_label = "OK" if all_ok else f"ERROR ({int(ExitCode.GATE_BLOCKED)})"
        lines = [f"[{status_label}] ri check all ({ws_id or ws.root.name})"]
        if cap_gates:
            lines.append("  Capability Gates:")
            lines.append(render_gates_table(cap_gates, indent="    "))
        summary_pairs = [
            (
                "privacy",
                _status_str(
                    "privacy" in skip_set,
                    privacy_ok,
                    f"{privacy_rep['scanned_files']} files" if privacy_rep else "0 files",
                ),
            ),
            (
                "consistency",
                _status_str(
                    "consistency" in skip_set,
                    consistency_ok,
                    (
                        f"{consistency_rep['docs_checked']} docs, "
                        f"{len(consistency_rep['synthetic_leaks'])} synthetic leaks"
                    )
                    if consistency_rep
                    else "0 docs",
                ),
            ),
            (
                "writing",
                _status_str("writing" in skip_set, writing_ok, f"{len(writing_reports)} docs"),
            ),
            (
                "stats_integrity",
                _status_str(
                    "stats-integrity" in skip_set,
                    stats_ok,
                    (
                        f"{len(stats_rep['docs'])} docs, "
                        f"{stats_rep['summary']['claims_checked']} claims"
                    )
                    if stats_rep
                    else "error",
                ),
            ),
            (
                "claim_drift",
                _status_str(
                    "claim-drift" in skip_set,
                    drift_ok,
                    (
                        f"{len(drift_rep['docs_checked'])} docs, "
                        f"{drift_rep['sentences_analyzed']} sentences"
                    )
                    if drift_rep
                    else "error",
                ),
            ),
            (
                "living_watch",
                _status_str(
                    "living-watch" in skip_set,
                    living_ok,
                    (
                        f"offline, {living_rep['counters']['sources_checked']} sources, "
                        f"{living_rep['counters']['deltas']} deltas"
                    )
                    if living_rep
                    else "error",
                ),
            ),
            (
                "provenance_chain",
                _status_str(
                    "provenance-chain" in skip_set,
                    prov_chain_ok,
                    (
                        f"{prov_chain_rep['chained_events']} chained, "
                        f"{prov_chain_rep['legacy_unchained_events']} legacy"
                    )
                    if prov_chain_rep
                    else "0 events",
                ),
            ),
        ]
        lines.append("  Audit Summary:")
        lines.append(render_kv(summary_pairs, indent="    "))
        human_text = "\n".join(lines)

    return emit_result(
        "ri check all",
        ok=all_ok,
        exit_code=ExitCode.OK if all_ok else ExitCode.GATE_BLOCKED,
        as_json=as_json,
        workspace_id=ws_id,
        locale=locale,
        capability_gates=cap_gates,
        warnings=warnings_list,
        errors=errors_list,
        human_text=human_text,
        quiet=quiet,
        telemetry={"check_durations_ms": check_durations_ms},
        data={
            "skipped": sorted(skip_set),
            "gates": gates_rep["gates"] if gates_rep is not None else {},
            "counters": gates_rep["counters"] if gates_rep is not None else {},
            "privacy": {
                "ok": privacy_ok,
                "skipped": "privacy" in skip_set,
                "scanned_files": privacy_rep["scanned_files"] if privacy_rep is not None else 0,
                "scopes": privacy_rep["scopes"] if privacy_rep is not None else {},
            },
            "consistency": {
                "ok": consistency_ok,
                "skipped": "consistency" in skip_set,
                "docs_checked": (
                    consistency_rep["docs_checked"] if consistency_rep is not None else 0
                ),
                "synthetic_leaks_count": (
                    len(consistency_rep["synthetic_leaks"])
                    if consistency_rep is not None
                    else 0
                ),
            },
            "writing_checked": len(writing_reports),
            "writing_ok": writing_ok,
            "stats_integrity": {
                "ok": stats_ok,
                "skipped": "stats-integrity" in skip_set,
                "docs_checked": len(stats_rep["docs"]) if stats_rep is not None else 0,
                "claims_checked": (
                    stats_rep["summary"]["claims_checked"] if stats_rep is not None else 0
                ),
                "errors_count": (
                    stats_rep["summary"]["errors"]
                    if stats_rep is not None
                    else (1 if stats_runtime_err else 0)
                ),
                "warnings_count": (
                    stats_rep["summary"]["warnings"] if stats_rep is not None else 0
                ),
            },
            "claim_drift": {
                "ok": drift_ok,
                "skipped": "claim-drift" in skip_set,
                "docs_checked": len(drift_rep["docs_checked"]) if drift_rep is not None else 0,
                "sentences_analyzed": (
                    drift_rep["sentences_analyzed"] if drift_rep is not None else 0
                ),
                "errors_count": (
                    drift_rep["counters"]["errors"]
                    if drift_rep is not None
                    else (1 if drift_runtime_err else 0)
                ),
                "warnings_count": (
                    drift_rep["counters"]["warnings"] if drift_rep is not None else 0
                ),
            },
            "living_watch": {
                "ok": living_ok,
                "skipped": "living-watch" in skip_set,
                "mode": "offline",
                "sources_checked": (
                    living_rep["counters"]["sources_checked"] if living_rep is not None else 0
                ),
                "deltas": living_rep["counters"]["deltas"] if living_rep is not None else 0,
                "blocking": (
                    living_rep["counters"]["blocking"]
                    if living_rep is not None
                    else (1 if living_runtime_err else 0)
                ),
            },
            "provenance_chain": {
                "ok": prov_chain_ok,
                "skipped": "provenance-chain" in skip_set,
                "events_total": (
                    prov_chain_rep["events_total"] if prov_chain_rep is not None else 0
                ),
                "chained_events": (
                    prov_chain_rep["chained_events"] if prov_chain_rep is not None else 0
                ),
                "legacy_unchained_events": (
                    prov_chain_rep["legacy_unchained_events"]
                    if prov_chain_rep is not None
                    else 0
                ),
                "head_sha256": (
                    prov_chain_rep["head_sha256"] if prov_chain_rep is not None else None
                ),
            },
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
        help=(
            "Run capability gates, stats-integrity, living-watch, claim-drift, consistency, "
            "writing lint, report, privacy, and combined 'all' checks."
        ),
    )
    p_check.set_defaults(
        handler=make_missing_subcommand_handler(
            p_check,
            "ri check",
            valid_subcommands=(
                "gates",
                "writing",
                "consistency",
                "report",
                "privacy",
                "all",
                "stats-integrity",
                "living-watch",
                "claim-drift",
            ),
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
        help="Scan provenance, outputs, cache, and traces for leaked API keys, tokens, or PII.",
    )
    p_privacy.add_argument(
        "--scope",
        action="append",
        choices=list(_VALID_PRIVACY_SCOPES),
        default=None,
        help="Optional scope(s) to scan (default: provenance, outputs, cache, traces).",
    )
    p_privacy.set_defaults(handler=handle_check_privacy)

    p_all = check_sub.add_parser(
        "all",
        parents=[GLOBAL_PARENT_PARSER],
        help=(
            "Run capability gates (CG1..CG5), privacy, consistency, writing, stats-integrity, "
            "claim-drift, offline living-watch, and provenance-chain verification."
        ),
    )
    p_all.add_argument("--stage", default=None, help="Optional Domain Pack stage for CG5.")
    p_all.add_argument("--strict", action="store_true", help="Enable strict enforcement.")
    p_all.add_argument(
        "--skip",
        action="append",
        default=None,
        metavar="CHECK",
        help=(
            "Skip specific check(s), repeatable or comma-separated ("
            + ", ".join(_CHECK_ALL_SKIPPABLE)
            + ")."
        ),
    )
    p_all.set_defaults(handler=handle_check_all)

    # Wave B pluggable `ri check` extensions (stats-integrity, living-watch, claim-drift).
    _load_extension_subcommands(CHECK_EXTENSION_MODULES, check_sub, GLOBAL_PARENT_PARSER)

    # --- `ri audit` ---------------------------------------------------------
    p_audit = subparsers.add_parser(
        "audit",
        parents=[GLOBAL_PARENT_PARSER],
        help=(
            "Layer B context-isolated entailment and citation-context verification bridges "
            "(zero LLM calls in Layer 0)."
        ),
    )
    p_audit.set_defaults(
        handler=make_missing_subcommand_handler(
            p_audit,
            "ri audit",
            valid_subcommands=(
                "prepare-entailment",
                "record-entailment",
                "prepare-citation-context",
                "record-citation-context",
            ),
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
