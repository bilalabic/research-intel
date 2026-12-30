"""CLI commands for Turkish academic ecosystem discovery & Semantic Scholar batch.

Registers top-level ``ri tr-discover`` with subcommands:
- ``ri tr-discover trdizin <query> [--limit N] [--save]``
- ``ri tr-discover trdizin-import (--input FILE | --stdin) [--save]``
- ``ri tr-discover dergipark-oai --base-url URL [--from-date YYYY-MM-DD] [--max-pages N] [--save]``
- ``ri tr-discover yok-plan <query> [--out FILE]``
- ``ri tr-discover yok-import (--input FILE | --stdin) [--save]``
- ``ri tr-discover harman-oai --base-url URL [--max-pages N] [--save]``
- ``ri tr-discover s2-batch (--input FILE | --stdin | --ids ID ...) [--save]``
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import sys
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Any

from research_intel.cli.app import GLOBAL_PARENT_PARSER

if TYPE_CHECKING:
    from research_intel.core.workspace import Workspace
    from research_intel.schemas.catalog import SourceRecord
    from research_intel.schemas.common import CliMessage, Locale


def _snapshot_catalog_ids(ws: Workspace | None, save: bool) -> set[str]:
    if not save or ws is None:
        return set()
    try:
        return {s.source_id for s in ws.load_catalog().sources}
    except (FileNotFoundError, ValueError):
        return set()


def _mark_unverified_tr_candidates(
    records: list[SourceRecord],
    *,
    ws: Workspace | None,
    save: bool,
    pre_existing_ids: set[str],
) -> None:
    """Ensure newly discovered unverified TR Dizin/OAI records start as UNVERIFIED_BLOCKED."""
    from research_intel.schemas.common import EvidenceTier, VerificationStatus

    for rec in records:
        if rec.verification.status != VerificationStatus.MANUAL_HITL_VERIFIED:
            rec.evidence_tier = EvidenceTier.UNVERIFIED_BLOCKED
            rec.lifecycle_status = "candidate"
            rec.verification.status = VerificationStatus.UNVERIFIED

    if save and ws is not None and records:
        catalog = ws.load_catalog()
        changed = False
        new_ids = {r.source_id for r in records if r.source_id not in pre_existing_ids}
        for src in catalog.sources:
            if (
                src.source_id in new_ids
                and src.verification.status != VerificationStatus.MANUAL_HITL_VERIFIED
            ):
                src.evidence_tier = EvidenceTier.UNVERIFIED_BLOCKED
                src.lifecycle_status = "candidate"
                src.verification.status = VerificationStatus.UNVERIFIED
                changed = True
        if changed:
            ws.save_catalog(catalog)


def _open_optional_workspace(
    explicit_ws: str | None,
    *,
    required: bool = False,
) -> tuple[Workspace | None, str | None, Locale | None, dict[str, str] | None, CliMessage | None]:
    from pydantic import ValidationError

    from research_intel.core.workspace import Workspace
    from research_intel.schemas.common import CliMessage

    ws: Workspace | None = None
    try:
        if explicit_ws is not None:
            ws = Workspace.open(explicit_ws)
        else:
            root = Workspace.find_root()
            if root is not None:
                ws = Workspace(root)
            elif required:
                raise FileNotFoundError("No workspace.json found at or above current directory.")
    except FileNotFoundError as exc:
        return (
            None,
            None,
            None,
            None,
            CliMessage(
                code="WORKSPACE_NOT_FOUND",
                message=str(exc),
                remediation="Run 'ri init' or pass '--workspace <dir>'.",
            ),
        )

    if ws is None:
        return None, None, None, None, None

    ws_id: str | None = None
    locale: Locale | None = None
    gates: dict[str, str] | None = None
    try:
        cfg = ws.load_config()
        ws_id = cfg.workspace_id
        locale = cfg.locale
    except (ValueError, ValidationError) as exc:
        if required or explicit_ws is not None:
            return (
                None,
                None,
                None,
                None,
                CliMessage(
                    code="WORKSPACE_SCHEMA_ERROR",
                    message=f"Invalid workspace.json: {exc}",
                    remediation="Run 'ri doctor' or repair workspace.json.",
                ),
            )
    except FileNotFoundError:
        pass
    try:
        gates = ws.load_state().capability_gates.as_status_dict()
    except (FileNotFoundError, ValueError):
        pass
    return ws, ws_id, locale, gates, None


def _split_csv_list(raw_values: list[str] | None) -> list[str]:
    if not raw_values:
        return []
    out: list[str] = []
    for item in raw_values:
        for piece in item.split(","):
            cleaned = piece.strip()
            if cleaned and cleaned not in out:
                out.append(cleaned)
    return out


def handle_tr_discover_root(args: argparse.Namespace) -> int:
    from research_intel.core.cli_envelope import emit_result
    from research_intel.schemas.common import CliMessage, ExitCode

    return emit_result(
        "ri tr-discover",
        ok=False,
        exit_code=ExitCode.USAGE_ERROR,
        as_json=bool(getattr(args, "json", False)),
        errors=[
            CliMessage(
                code="MISSING_SUBCOMMAND",
                message=(
                    "Specify a subcommand: trdizin, trdizin-import, dergipark-oai, "
                    "yok-plan, yok-import, harman-oai, or s2-batch."
                ),
                remediation="Run 'ri tr-discover --help' to view available subcommands.",
            )
        ],
    )


def handle_trdizin(args: argparse.Namespace) -> int:
    from research_intel.core.cli_envelope import emit_result
    from research_intel.core.io_utils import load_structured_input
    from research_intel.discovery.orchestrator import _append_search_log_entry
    from research_intel.discovery.tr_dizin import search_trdizin
    from research_intel.schemas.common import CliMessage, ExitCode

    as_json = bool(getattr(args, "json", False))
    payload: dict[str, Any] = {}
    if getattr(args, "input", None) is not None or bool(getattr(args, "stdin", False)):
        try:
            loaded = load_structured_input(args.input, args.stdin)
        except (FileNotFoundError, ValueError) as exc:
            return emit_result(
                "ri tr-discover trdizin",
                ok=False,
                exit_code=ExitCode.USAGE_ERROR,
                as_json=as_json,
                errors=[CliMessage(code="INVALID_INPUT", message=str(exc))],
            )
        if not isinstance(loaded, dict):
            return emit_result(
                "ri tr-discover trdizin",
                ok=False,
                exit_code=ExitCode.USAGE_ERROR,
                as_json=as_json,
                errors=[
                    CliMessage(
                        code="INVALID_INPUT",
                        message="Structured TR Dizin query input must be a JSON/YAML object.",
                    )
                ],
            )
        payload = loaded

    query = args.query or payload.get("query")
    if not isinstance(query, str) or not query.strip():
        return emit_result(
            "ri tr-discover trdizin",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            errors=[
                CliMessage(
                    code="MISSING_QUERY",
                    message=(
                        "Provide a search query argument or {'query': '...'} "
                        "via --input/--stdin."
                    ),
                )
            ],
        )

    save = bool(args.save or payload.get("save", False))
    ws, ws_id, locale, gates, ws_err = _open_optional_workspace(
        getattr(args, "workspace", None),
        required=save,
    )
    if ws_err is not None:
        return emit_result(
            "ri tr-discover trdizin",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            errors=[ws_err],
        )

    limit = int(args.limit if args.limit is not None else payload.get("limit", 20))
    page = int(args.page if args.page is not None else payload.get("page", 1))

    pre_ids = _snapshot_catalog_ids(ws, save)
    res = search_trdizin(
        query,
        limit=limit,
        page=page,
        ws=ws,
        save=save,
    )
    if res.ok:
        _mark_unverified_tr_candidates(
            res.records, ws=ws, save=save, pre_existing_ids=pre_ids
        )
        if save and ws is not None:
            _append_search_log_entry(
                ws,
                tool_name="ri tr-discover trdizin",
                branch="database_register",
                source_kind="api_search",
                query=res.query,
                providers=["tr_dizin"],
                raw_count=len(res.records),
                dedup_count=len(res.records),
                saved_count=res.saved_count,
                saved=True,
                per_provider_counts={"tr_dizin": len(res.records)},
                source_ids=[r.source_id for r in res.records],
                provenance_event_id=res.provenance_event_id,
            )
    return emit_result(
        "ri tr-discover trdizin",
        ok=res.ok,
        exit_code=res.exit_code,
        as_json=as_json,
        workspace_id=ws_id,
        locale=locale,
        capability_gates=gates,
        warnings=res.warnings,
        errors=res.errors,
        provenance_event_id=res.provenance_event_id,
        telemetry=res.telemetry,
        data={
            "query": res.query,
            "total_hits": res.total_hits,
            "count": len(res.records),
            "saved_count": res.saved_count,
            "from_cache": res.from_cache,
            "circuit_open": res.circuit_open,
            "records": [r.model_dump(mode="json", by_alias=True) for r in res.records],
        },
    )


def _prepare_trdizin_stdin_csv(raw_text: str) -> str:
    """Convert TR Dizin stdin text (UTF-8 CSV or JSON rows/object) into UTF-8 CSV text."""
    stripped = raw_text.strip()
    if not stripped:
        raise ValueError("TR Dizin stdin payload is empty.")
    if not stripped.startswith(("{", "[")):
        return raw_text

    try:
        parsed = json.loads(stripped)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON input for trdizin-import: {exc}") from exc

    if isinstance(parsed, dict) and isinstance(parsed.get("csv"), str):
        csv_text = parsed["csv"]
        if not csv_text.strip():
            raise ValueError("TR Dizin JSON 'csv' payload is empty.")
        return csv_text

    rows: list[dict[str, Any]]
    if isinstance(parsed, list):
        rows = [item for item in parsed if isinstance(item, dict)]
    elif isinstance(parsed, dict):
        nested = parsed.get("records") or parsed.get("rows") or parsed.get("items")
        if isinstance(nested, list):
            rows = [item for item in nested if isinstance(item, dict)]
        else:
            rows = [parsed]
    else:
        raise ValueError("TR Dizin JSON stdin input must be an object or list of row objects.")

    if not rows:
        raise ValueError("No TR Dizin rows found in JSON stdin payload.")

    fieldnames: list[str] = []
    for row in rows:
        for key in row:
            ks = str(key)
            if ks not in fieldnames:
                fieldnames.append(ks)

    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=fieldnames, extrasaction="ignore")
    writer.writeheader()
    for row in rows:
        flat: dict[str, str] = {}
        for k in fieldnames:
            val = row.get(k)
            if val is None:
                flat[k] = ""
            elif isinstance(val, list):
                flat[k] = "; ".join(str(x) for x in val if x is not None)
            else:
                flat[k] = str(val)
        writer.writerow(flat)
    return buf.getvalue()


def handle_trdizin_import(args: argparse.Namespace) -> int:
    from research_intel.core.cli_envelope import emit_result
    from research_intel.core.io_utils import read_stdin_text, write_text_utf8
    from research_intel.core.security import redact_secrets
    from research_intel.discovery.orchestrator import _append_search_log_entry
    from research_intel.discovery.tr_dizin import import_trdizin_export
    from research_intel.schemas.common import CliMessage, ExitCode

    as_json = bool(getattr(args, "json", False))
    quiet = bool(getattr(args, "quiet", False))
    save = bool(args.save)
    ws, ws_id, locale, gates, ws_err = _open_optional_workspace(
        getattr(args, "workspace", None),
        required=save,
    )
    if ws_err is not None:
        return emit_result(
            "ri tr-discover trdizin-import",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            errors=[ws_err],
        )

    stdin_flag = bool(getattr(args, "stdin", False))
    raw_input = getattr(args, "input", None)
    use_stdin = stdin_flag or (raw_input is not None and str(raw_input) == "-")

    if raw_input is not None and stdin_flag and str(raw_input) != "-":
        return emit_result(
            "ri tr-discover trdizin-import",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=ws_id,
            locale=locale,
            errors=[
                CliMessage(
                    code="CONFLICTING_INPUT",
                    message="Specify either --input <file> or --stdin, not both.",
                )
            ],
        )

    if not raw_input and not use_stdin:
        return emit_result(
            "ri tr-discover trdizin-import",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=ws_id,
            locale=locale,
            errors=[
                CliMessage(
                    code="MISSING_INPUT",
                    message=(
                        "Specify --input <file.csv|file.xlsx> or --stdin for TR Dizin import."
                    ),
                )
            ],
        )

    pre_ids = _snapshot_catalog_ids(ws, save)
    try:
        if use_stdin:
            csv_text = _prepare_trdizin_stdin_csv(read_stdin_text())
            tmp_parent: Path | None = None
            if ws is not None:
                tmp_parent = ws.research_dir / "tmp"
                tmp_parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(
                dir=tmp_parent,
                prefix="trdizin-stdin-",
            ) as tmp_dir:
                staged = Path(tmp_dir) / "stdin-trdizin.csv"
                write_text_utf8(staged, csv_text)
                res = import_trdizin_export(
                    staged,
                    ws=ws,
                    save=save,
                    attested_by=args.attested_by,
                    notes=args.notes,
                )
            reported_input_path = "stdin"
            log_query = "stdin:trdizin-import"
        else:
            if raw_input is None:
                raise RuntimeError("Input file path is required when not reading from stdin.")
            res = import_trdizin_export(
                str(raw_input),
                ws=ws,
                save=save,
                attested_by=args.attested_by,
                notes=args.notes,
            )
            reported_input_path = res.input_path
            log_query = Path(res.input_path).name
    except (FileNotFoundError, ValueError) as exc:
        return emit_result(
            "ri tr-discover trdizin-import",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=ws_id,
            locale=locale,
            errors=[CliMessage(code="TRDIZIN_IMPORT_ERROR", message=redact_secrets(str(exc)))],
        )

    _mark_unverified_tr_candidates(res.records, ws=ws, save=save, pre_existing_ids=pre_ids)
    if save and ws is not None:
        _append_search_log_entry(
            ws,
            tool_name="ri tr-discover trdizin-import",
            branch="database_register",
            source_kind="local_import",
            query=log_query,
            providers=["tr_dizin"],
            raw_count=len(res.records),
            dedup_count=len(res.records),
            saved_count=res.saved_count,
            saved=True,
            per_provider_counts={"tr_dizin": len(res.records)},
            source_ids=[r.source_id for r in res.records],
            provenance_event_id=res.provenance_event_id,
        )

    return emit_result(
        "ri tr-discover trdizin-import",
        ok=True,
        exit_code=ExitCode.OK,
        as_json=as_json,
        workspace_id=ws_id,
        locale=locale,
        capability_gates=gates,
        warnings=res.warnings,
        provenance_event_id=res.provenance_event_id,
        quiet=quiet,
        data={
            "input_path": reported_input_path,
            "format": res.detected_format,
            "imported_count": len(res.records),
            "saved_count": res.saved_count,
            "records": [r.model_dump(mode="json", by_alias=True) for r in res.records],
        },
    )


def handle_dergipark_oai(args: argparse.Namespace) -> int:
    from research_intel.core.cli_envelope import emit_result
    from research_intel.core.security import redact_secrets
    from research_intel.discovery.dergipark_oai import harvest_dergipark_oai
    from research_intel.discovery.orchestrator import _append_search_log_entry
    from research_intel.schemas.common import CliMessage, ExitCode

    as_json = bool(getattr(args, "json", False))
    save = bool(args.save)
    ws, ws_id, locale, gates, ws_err = _open_optional_workspace(
        getattr(args, "workspace", None),
        required=save,
    )
    if ws_err is not None:
        return emit_result(
            "ri tr-discover dergipark-oai",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            errors=[ws_err],
        )

    pre_ids = _snapshot_catalog_ids(ws, save)
    try:
        res = harvest_dergipark_oai(
            args.base_url,
            from_date=args.from_date,
            until_date=args.until_date,
            set_spec=args.set_spec,
            max_pages=args.max_pages,
            ws=ws,
            save=save,
        )
    except ValueError as exc:
        return emit_result(
            "ri tr-discover dergipark-oai",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=ws_id,
            locale=locale,
            errors=[CliMessage(code="INVALID_OAI_ARGS", message=redact_secrets(str(exc)))],
        )

    if res.ok:
        _mark_unverified_tr_candidates(
            res.records, ws=ws, save=save, pre_existing_ids=pre_ids
        )
        if save and ws is not None:
            _append_search_log_entry(
                ws,
                tool_name="ri tr-discover dergipark-oai",
                branch="database_register",
                source_kind="api_search",
                query=res.base_url,
                providers=[res.authority],
                raw_count=len(res.records),
                dedup_count=len(res.records),
                saved_count=res.saved_count,
                saved=True,
                per_provider_counts={res.authority: len(res.records)},
                source_ids=[r.source_id for r in res.records],
                provenance_event_id=res.provenance_event_id,
            )

    return emit_result(
        "ri tr-discover dergipark-oai",
        ok=res.ok,
        exit_code=res.exit_code,
        as_json=as_json,
        workspace_id=ws_id,
        locale=locale,
        capability_gates=gates,
        warnings=res.warnings,
        errors=res.errors,
        provenance_event_id=res.provenance_event_id,
        telemetry=res.telemetry,
        data={
            "base_url": res.base_url,
            "authority": res.authority,
            "pages_fetched": res.pages_fetched,
            "cache_hits": res.cache_hits,
            "deleted_skipped": res.deleted_skipped,
            "truncated": res.truncated,
            "next_resumption_token": res.next_resumption_token,
            "count": len(res.records),
            "saved_count": res.saved_count,
            "records": [r.model_dump(mode="json", by_alias=True) for r in res.records],
        },
    )


def handle_yok_plan(args: argparse.Namespace) -> int:
    from research_intel.core.cli_envelope import emit_result
    from research_intel.core.io_utils import load_structured_input, write_json, write_text_utf8
    from research_intel.discovery.yok_hitl import (
        build_yok_search_plan,
        render_yok_search_plan_markdown,
    )
    from research_intel.schemas.common import CliMessage, ExitCode

    as_json = bool(getattr(args, "json", False))
    payload: dict[str, Any] = {}
    if getattr(args, "input", None) is not None or bool(getattr(args, "stdin", False)):
        try:
            loaded = load_structured_input(args.input, args.stdin)
        except (FileNotFoundError, ValueError) as exc:
            return emit_result(
                "ri tr-discover yok-plan",
                ok=False,
                exit_code=ExitCode.USAGE_ERROR,
                as_json=as_json,
                errors=[CliMessage(code="INVALID_INPUT", message=str(exc))],
            )
        if not isinstance(loaded, dict):
            return emit_result(
                "ri tr-discover yok-plan",
                ok=False,
                exit_code=ExitCode.USAGE_ERROR,
                as_json=as_json,
                errors=[
                    CliMessage(
                        code="INVALID_INPUT",
                        message="Structured YÖK plan input must be a JSON/YAML object.",
                    )
                ],
            )
        payload = loaded

    query = args.query or payload.get("query")
    if not isinstance(query, str) or not query.strip():
        return emit_result(
            "ri tr-discover yok-plan",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            errors=[
                CliMessage(
                    code="MISSING_QUERY",
                    message=(
                        "Provide a search query argument or {'query': '...'} "
                        "via --input/--stdin."
                    ),
                )
            ],
        )

    ws, ws_id, locale, gates, ws_err = _open_optional_workspace(
        getattr(args, "workspace", None),
        required=False,
    )
    if ws_err is not None:
        return emit_result(
            "ri tr-discover yok-plan",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            errors=[ws_err],
        )

    keywords = _split_csv_list(args.keywords)
    if not keywords and isinstance(payload.get("keywords"), list):
        keywords = [str(k).strip() for k in payload["keywords"] if str(k).strip()]

    thesis_types = _split_csv_list(args.thesis_types)
    if not thesis_types and isinstance(payload.get("thesis_types"), list):
        thesis_types = [str(t).strip() for t in payload["thesis_types"] if str(t).strip()]
    if not thesis_types:
        thesis_types = ["master", "phd"]

    year_from = args.year_from if args.year_from is not None else payload.get("year_from")
    year_to = args.year_to if args.year_to is not None else payload.get("year_to")

    try:
        plan = build_yok_search_plan(
            query,
            keywords=keywords,
            year_from=int(year_from) if year_from is not None else None,
            year_to=int(year_to) if year_to is not None else None,
            thesis_types=thesis_types,
        )
    except ValueError as exc:
        return emit_result(
            "ri tr-discover yok-plan",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=ws_id,
            locale=locale,
            errors=[CliMessage(code="INVALID_YOK_PLAN", message=str(exc))],
        )

    out_written: str | None = None
    if args.out:
        out_path = Path(args.out).resolve()
        if out_path.suffix.lower() == ".json":
            write_json(out_path, plan)
        else:
            write_text_utf8(out_path, render_yok_search_plan_markdown(plan))
        out_written = str(out_path)

    return emit_result(
        "ri tr-discover yok-plan",
        ok=True,
        exit_code=ExitCode.OK,
        as_json=as_json,
        workspace_id=ws_id,
        locale=locale,
        capability_gates=gates,
        data={
            "plan": plan,
            "output_path": out_written,
        },
    )


def handle_yok_import(args: argparse.Namespace) -> int:
    from research_intel.core.cli_envelope import emit_result
    from research_intel.core.io_utils import load_structured_input
    from research_intel.core.security import redact_secrets
    from research_intel.discovery.orchestrator import _append_search_log_entry
    from research_intel.discovery.yok_hitl import import_yok_thesis
    from research_intel.schemas.common import CliMessage, ExitCode

    as_json = bool(getattr(args, "json", False))
    save = bool(args.save)
    ws, ws_id, locale, gates, ws_err = _open_optional_workspace(
        getattr(args, "workspace", None),
        required=save,
    )
    if ws_err is not None:
        return emit_result(
            "ri tr-discover yok-import",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            errors=[ws_err],
        )

    if not args.input and not args.stdin:
        return emit_result(
            "ri tr-discover yok-import",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=ws_id,
            locale=locale,
            errors=[
                CliMessage(
                    code="MISSING_INPUT",
                    message="Specify --input <file.json> or --stdin for YÖK thesis import.",
                )
            ],
        )

    try:
        loaded = load_structured_input(args.input, args.stdin)
    except (FileNotFoundError, ValueError) as exc:
        return emit_result(
            "ri tr-discover yok-import",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=ws_id,
            locale=locale,
            errors=[CliMessage(code="INVALID_INPUT", message=redact_secrets(str(exc)))],
        )

    items: list[dict[str, Any]]
    if isinstance(loaded, dict):
        if isinstance(loaded.get("theses"), list):
            items = [x for x in loaded["theses"] if isinstance(x, dict)]
        elif isinstance(loaded.get("items"), list):
            items = [x for x in loaded["items"] if isinstance(x, dict)]
        else:
            items = [loaded]
    elif isinstance(loaded, list):
        items = [x for x in loaded if isinstance(x, dict)]
    else:
        return emit_result(
            "ri tr-discover yok-import",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=ws_id,
            locale=locale,
            errors=[
                CliMessage(
                    code="INVALID_INPUT",
                    message="YÖK thesis import input must be a JSON/YAML object or array.",
                )
            ],
        )

    if not items:
        return emit_result(
            "ri tr-discover yok-import",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=ws_id,
            locale=locale,
            errors=[
                CliMessage(code="EMPTY_INPUT", message="No YÖK thesis entries found in input.")
            ],
        )

    imported_records: list[dict[str, Any]] = []
    warnings: list[CliMessage] = []
    saved_count = 0
    pdf_verified_count = 0
    last_prov_id: str | None = None

    for item in items:
        missing = [
            f
            for f in ("thesis_no", "title", "author", "year", "university")
            if item.get(f) in (None, "")
        ]
        if missing:
            return emit_result(
                "ri tr-discover yok-import",
                ok=False,
                exit_code=ExitCode.USAGE_ERROR,
                as_json=as_json,
                workspace_id=ws_id,
                locale=locale,
                errors=[
                    CliMessage(
                        code="MISSING_REQUIRED_FIELDS",
                        message=(
                            "YÖK thesis entry missing required field(s): "
                            f"{', '.join(missing)}."
                        ),
                    )
                ],
            )
        try:
            res = import_yok_thesis(
                ws,
                thesis_no=str(item["thesis_no"]),
                title=str(item["title"]),
                author=item["author"],
                year=int(item["year"]),
                university=str(item["university"]),
                advisor=item.get("advisor"),
                thesis_type=item.get("thesis_type", "master"),
                pdf_path=item.get("pdf_path"),
                abstract=item.get("abstract"),
                language=str(item.get("language") or "tr"),
                attested_by=str(item.get("attested_by") or "researcher"),
                notes=item.get("notes"),
                save=save,
            )
        except (FileNotFoundError, ValueError) as exc:
            return emit_result(
                "ri tr-discover yok-import",
                ok=False,
                exit_code=ExitCode.USAGE_ERROR,
                as_json=as_json,
                workspace_id=ws_id,
                locale=locale,
                errors=[CliMessage(code="YOK_IMPORT_ERROR", message=redact_secrets(str(exc)))],
            )

        imported_records.append(res.record.model_dump(mode="json", by_alias=True))
        warnings.extend(res.warnings)
        if res.saved:
            saved_count += 1
        if res.pdf_verified:
            pdf_verified_count += 1
        if res.provenance_event_id:
            last_prov_id = res.provenance_event_id

    if save and ws is not None and imported_records:
        _append_search_log_entry(
            ws,
            tool_name="ri tr-discover yok-import",
            branch="database_register",
            source_kind="local_import",
            query=Path(args.input).name if args.input else "stdin:yok-import",
            providers=["yok_tez"],
            raw_count=len(imported_records),
            dedup_count=len(imported_records),
            saved_count=saved_count,
            saved=True,
            per_provider_counts={"yok_tez": len(imported_records)},
            source_ids=[str(r["source_id"]) for r in imported_records],
            provenance_event_id=last_prov_id,
        )

    return emit_result(
        "ri tr-discover yok-import",
        ok=True,
        exit_code=ExitCode.OK,
        as_json=as_json,
        workspace_id=ws_id,
        locale=locale,
        capability_gates=gates,
        warnings=warnings,
        provenance_event_id=last_prov_id,
        data={
            "imported_count": len(imported_records),
            "saved_count": saved_count,
            "pdf_verified_count": pdf_verified_count,
            "records": imported_records,
        },
    )


def handle_harman_oai(args: argparse.Namespace) -> int:
    from research_intel.core.cli_envelope import emit_result
    from research_intel.core.security import redact_secrets
    from research_intel.discovery.orchestrator import _append_search_log_entry
    from research_intel.discovery.yok_hitl import harvest_institutional_oai
    from research_intel.schemas.common import CliMessage, ExitCode

    as_json = bool(getattr(args, "json", False))
    save = bool(args.save)
    ws, ws_id, locale, gates, ws_err = _open_optional_workspace(
        getattr(args, "workspace", None),
        required=save,
    )
    if ws_err is not None:
        return emit_result(
            "ri tr-discover harman-oai",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            errors=[ws_err],
        )

    pre_ids = _snapshot_catalog_ids(ws, save)
    try:
        res = harvest_institutional_oai(
            args.base_url,
            from_date=args.from_date,
            until_date=args.until_date,
            set_spec=args.set_spec,
            max_pages=args.max_pages,
            ws=ws,
            save=save,
        )
    except ValueError as exc:
        return emit_result(
            "ri tr-discover harman-oai",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=ws_id,
            locale=locale,
            errors=[CliMessage(code="HARMAN_OAI_BLOCKED", message=redact_secrets(str(exc)))],
        )

    if res.ok:
        _mark_unverified_tr_candidates(
            res.records, ws=ws, save=save, pre_existing_ids=pre_ids
        )
        if save and ws is not None:
            _append_search_log_entry(
                ws,
                tool_name="ri tr-discover harman-oai",
                branch="database_register",
                source_kind="api_search",
                query=res.base_url,
                providers=[res.authority],
                raw_count=len(res.records),
                dedup_count=len(res.records),
                saved_count=res.saved_count,
                saved=True,
                per_provider_counts={res.authority: len(res.records)},
                source_ids=[r.source_id for r in res.records],
                provenance_event_id=res.provenance_event_id,
            )

    return emit_result(
        "ri tr-discover harman-oai",
        ok=res.ok,
        exit_code=res.exit_code,
        as_json=as_json,
        workspace_id=ws_id,
        locale=locale,
        capability_gates=gates,
        warnings=res.warnings,
        errors=res.errors,
        provenance_event_id=res.provenance_event_id,
        telemetry=res.telemetry,
        data={
            "base_url": res.base_url,
            "authority": res.authority,
            "pages_fetched": res.pages_fetched,
            "cache_hits": res.cache_hits,
            "deleted_skipped": res.deleted_skipped,
            "truncated": res.truncated,
            "next_resumption_token": res.next_resumption_token,
            "count": len(res.records),
            "saved_count": res.saved_count,
            "records": [r.model_dump(mode="json", by_alias=True) for r in res.records],
        },
    )


def _load_s2_ids_from_args(args: argparse.Namespace) -> tuple[list[str], str, bool]:
    """Parse paper IDs, optional fields override, and save flag from --ids/--input/--stdin."""
    from research_intel.core.io_utils import read_text_utf8
    from research_intel.discovery.semantic_scholar import S2_DEFAULT_FIELDS

    ids: list[str] = []
    fields: str = args.fields or S2_DEFAULT_FIELDS
    save_override = False

    if args.ids:
        for token in args.ids:
            for piece in str(token).split(","):
                cleaned = piece.strip()
                if cleaned:
                    ids.append(cleaned)

    if args.input is not None or bool(args.stdin):
        if args.stdin or str(args.input) == "-":
            buf = getattr(sys.stdin, "buffer", None)
            raw_text = (
                buf.read().decode("utf-8-sig")
                if buf is not None
                else sys.stdin.read().lstrip("\ufeff")
            )
        else:
            p = Path(args.input)
            if not p.is_file():
                raise FileNotFoundError(f"Input file not found: {p}")
            raw_text = read_text_utf8(p)

        stripped = raw_text.strip()
        if not stripped:
            raise ValueError("Semantic Scholar batch input is empty.")

        parsed: Any = None
        if stripped.startswith(("{", "[")):
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError as exc:
                raise ValueError(f"Invalid JSON input for s2-batch: {exc}") from exc

        if isinstance(parsed, list):
            for entry in parsed:
                if isinstance(entry, str) and entry.strip():
                    ids.append(entry.strip())
                elif isinstance(entry, dict):
                    val = entry.get("id") or entry.get("paperId") or entry.get("doi")
                    if val:
                        ids.append(str(val).strip())
        elif isinstance(parsed, dict):
            raw_list = parsed.get("ids") or parsed.get("paper_ids") or []
            if not isinstance(raw_list, list):
                raise ValueError("JSON object for s2-batch must contain an 'ids' list.")
            for entry in raw_list:
                if entry is not None and str(entry).strip():
                    ids.append(str(entry).strip())
            if isinstance(parsed.get("fields"), str) and parsed["fields"].strip():
                fields = parsed["fields"].strip()
            if parsed.get("save") is True:
                save_override = True
        else:
            # Plain text newline- or comma-delimited paper IDs
            for line in stripped.splitlines():
                line_clean = line.strip()
                if not line_clean or line_clean.startswith("#"):
                    continue
                for piece in line_clean.split(","):
                    if piece.strip():
                        ids.append(piece.strip())

    return ids, fields, save_override


def handle_s2_batch(args: argparse.Namespace) -> int:
    from research_intel.core.cli_envelope import emit_result
    from research_intel.core.security import redact_secrets
    from research_intel.discovery.orchestrator import _append_search_log_entry
    from research_intel.discovery.semantic_scholar import fetch_papers_batch
    from research_intel.schemas.common import CliMessage, ExitCode

    as_json = bool(getattr(args, "json", False))
    try:
        ids, fields, save_override = _load_s2_ids_from_args(args)
    except (FileNotFoundError, ValueError) as exc:
        return emit_result(
            "ri tr-discover s2-batch",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            errors=[CliMessage(code="INVALID_INPUT", message=redact_secrets(str(exc)))],
        )

    if not ids:
        return emit_result(
            "ri tr-discover s2-batch",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            errors=[
                CliMessage(
                    code="MISSING_PAPER_IDS",
                    message="Provide paper IDs via --ids, --input <file>, or --stdin.",
                )
            ],
        )

    save = bool(args.save or save_override)
    ws, ws_id, locale, gates, ws_err = _open_optional_workspace(
        getattr(args, "workspace", None),
        required=save,
    )
    if ws_err is not None:
        return emit_result(
            "ri tr-discover s2-batch",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            errors=[ws_err],
        )

    try:
        res = fetch_papers_batch(
            ids,
            fields=fields,
            ws=ws,
            save=save,
        )
    except ValueError as exc:
        return emit_result(
            "ri tr-discover s2-batch",
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=ws_id,
            locale=locale,
            errors=[CliMessage(code="INVALID_PAPER_IDS", message=redact_secrets(str(exc)))],
        )

    if res.ok and save and ws is not None:
        _append_search_log_entry(
            ws,
            tool_name="ri tr-discover s2-batch",
            branch="database_register",
            source_kind="api_search",
            query=f"s2_batch:{len(ids)}_ids",
            providers=["semantic_scholar"],
            raw_count=len(res.records),
            dedup_count=len(res.records),
            saved_count=res.saved_count,
            saved=True,
            per_provider_counts={"semantic_scholar": len(res.records)},
            source_ids=[r.source_id for r in res.records],
            provenance_event_id=res.provenance_event_id,
        )

    return emit_result(
        "ri tr-discover s2-batch",
        ok=res.ok,
        exit_code=res.exit_code,
        as_json=as_json,
        workspace_id=ws_id,
        locale=locale,
        capability_gates=gates,
        warnings=res.warnings,
        errors=res.errors,
        provenance_event_id=res.provenance_event_id,
        telemetry=res.telemetry,
        data={
            "requested_count": res.requested_count,
            "resolved_count": res.resolved_count,
            "not_found_ids": res.not_found_ids,
            "chunks_sent": res.chunks_sent,
            "cache_hits": res.cache_hits,
            "saved_count": res.saved_count,
            "records": [r.model_dump(mode="json", by_alias=True) for r in res.records],
        },
    )


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Register ``ri tr-discover`` and all Turkish ecosystem + Semantic Scholar subcommands."""
    p_root = subparsers.add_parser(
        "tr-discover",
        parents=[GLOBAL_PARENT_PARSER],
        help="Turkish academic discovery (TR Dizin, DergiPark OAI, YÖK HITL, Harman) & S2 batch.",
    )
    p_root.set_defaults(handler=handle_tr_discover_root)
    sub = p_root.add_subparsers(
        dest="tr_discover_action",
        metavar="<trdizin|trdizin-import|dergipark-oai|yok-plan|yok-import|harman-oai|s2-batch>",
    )

    p_trd = sub.add_parser(
        "trdizin",
        parents=[GLOBAL_PARENT_PARSER],
        help="Query TR Dizin official JSON API (>=2s pacing, fail-closed 403/429 breaker).",
    )
    p_trd.add_argument("query", nargs="?", default=None, help="Search query text.")
    p_trd.add_argument("--limit", type=int, default=None, help="Maximum records (default: 20).")
    p_trd.add_argument("--page", type=int, default=None, help="1-based results page (default: 1).")
    p_trd.add_argument(
        "--save",
        action="store_true",
        help="Save candidates to sources/catalog.json.",
    )
    p_trd.add_argument("--input", default=None, help="UTF-8 JSON/YAML query spec file.")
    p_trd.add_argument("--stdin", action="store_true", help="Read JSON query spec from stdin.")
    p_trd.set_defaults(handler=handle_trdizin)

    p_trd_imp = sub.add_parser(
        "trdizin-import",
        parents=[GLOBAL_PARENT_PARSER],
        help="Import offline TR Dizin CSV or XLSX export (or --stdin) into catalog candidates.",
    )
    p_trd_imp.add_argument(
        "--input",
        default=None,
        help="Path to TR Dizin .csv or .xlsx export, or '-' to read UTF-8 CSV/JSON from stdin.",
    )
    p_trd_imp.add_argument(
        "--stdin",
        action="store_true",
        help="Read UTF-8 CSV or JSON TR Dizin export payload from stdin (PowerShell 5.1 safe).",
    )
    p_trd_imp.add_argument("--save", action="store_true", help="Save imported records to catalog.")
    p_trd_imp.add_argument("--attested-by", default="researcher", help="Attester role/identifier.")
    p_trd_imp.add_argument("--notes", default=None, help="Optional import note.")
    p_trd_imp.set_defaults(handler=handle_trdizin_import)

    p_dp = sub.add_parser(
        "dergipark-oai",
        parents=[GLOBAL_PARENT_PARSER],
        help="Harvest a targeted DergiPark journal via OAI-PMH v2.0 (oai_dc, zero HTML scraping).",
    )
    p_dp.add_argument("--base-url", required=True, help="HTTPS OAI-PMH base URL for the journal.")
    p_dp.add_argument("--from-date", default=None, help="Optional OAI-PMH from date (YYYY-MM-DD).")
    p_dp.add_argument(
        "--until-date", default=None, help="Optional OAI-PMH until date (YYYY-MM-DD)."
    )
    p_dp.add_argument("--set", dest="set_spec", default=None, help="Optional OAI-PMH setSpec.")
    p_dp.add_argument(
        "--max-pages", type=int, default=5, help="Max resumptionToken pages (default: 5)."
    )
    p_dp.add_argument("--save", action="store_true", help="Save harvested records to catalog.")
    p_dp.set_defaults(handler=handle_dergipark_oai)

    p_yok_plan = sub.add_parser(
        "yok-plan",
        parents=[GLOBAL_PARENT_PARSER],
        help="Generate a strict HITL YÖK Ulusal Tez Merkezi search plan & metadata template.",
    )
    p_yok_plan.add_argument("query", nargs="?", default=None, help="Primary thesis topic query.")
    p_yok_plan.add_argument(
        "--keywords",
        action="append",
        default=None,
        help="Additional comma-separated or repeated keywords.",
    )
    p_yok_plan.add_argument("--year-from", type=int, default=None, help="Minimum thesis year.")
    p_yok_plan.add_argument("--year-to", type=int, default=None, help="Maximum thesis year.")
    p_yok_plan.add_argument(
        "--thesis-types",
        action="append",
        default=None,
        help="Thesis types: master, phd (default: both).",
    )
    p_yok_plan.add_argument("--out", default=None, help="Optional output path (.md or .json).")
    p_yok_plan.add_argument("--input", default=None, help="UTF-8 JSON/YAML plan spec file.")
    p_yok_plan.add_argument("--stdin", action="store_true", help="Read plan spec from stdin.")
    p_yok_plan.set_defaults(handler=handle_yok_plan)

    p_yok_imp = sub.add_parser(
        "yok-import",
        parents=[GLOBAL_PARENT_PARSER],
        help="Import a manually retrieved YÖK thesis (verifies local PDF SHA-256 if provided).",
    )
    p_yok_imp.add_argument("--input", default=None, help="Path to UTF-8 JSON/YAML thesis metadata.")
    p_yok_imp.add_argument(
        "--stdin", action="store_true", help="Read JSON/YAML metadata from stdin."
    )
    p_yok_imp.add_argument("--save", action="store_true", help="Save thesis record to catalog.")
    p_yok_imp.set_defaults(handler=handle_yok_import)

    p_harman = sub.add_parser(
        "harman-oai",
        parents=[GLOBAL_PARENT_PARSER],
        help="Harvest institutional repositories or ULAKBİM Harman via OAI-PMH v2.0 (allowlisted).",
    )
    p_harman.add_argument("--base-url", required=True, help="Allowlisted HTTPS OAI-PMH base URL.")
    p_harman.add_argument(
        "--from-date", default=None, help="Optional OAI-PMH from date (YYYY-MM-DD)."
    )
    p_harman.add_argument(
        "--until-date", default=None, help="Optional OAI-PMH until date (YYYY-MM-DD)."
    )
    p_harman.add_argument("--set", dest="set_spec", default=None, help="Optional OAI-PMH setSpec.")
    p_harman.add_argument("--max-pages", type=int, default=5, help="Max resumptionToken pages.")
    p_harman.add_argument("--save", action="store_true", help="Save harvested records to catalog.")
    p_harman.set_defaults(handler=handle_harman_oai)

    p_s2 = sub.add_parser(
        "s2-batch",
        parents=[GLOBAL_PARENT_PARSER],
        help=(
            "Batch-fetch Semantic Scholar papers via POST /graph/v1/paper/batch "
            "(x-api-key header)."
        ),
    )
    p_s2.add_argument(
        "--input", default=None, help="File with paper IDs (JSON list/object or text)."
    )
    p_s2.add_argument("--stdin", action="store_true", help="Read paper IDs from stdin.")
    p_s2.add_argument("--ids", nargs="+", default=None, help="One or more paper IDs or DOIs.")
    p_s2.add_argument(
        "--fields", default=None, help="Optional comma-separated S2 Graph API fields."
    )
    p_s2.add_argument("--save", action="store_true", help="Save resolved papers to catalog.")
    p_s2.set_defaults(handler=handle_s2_batch)
