"""CLI commands for deterministic academic statistics: ``ri stats <test> (--input|--stdin)``."""

from __future__ import annotations

import argparse
import json
import math
from dataclasses import asdict
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from research_intel.cli.app import GLOBAL_PARENT_PARSER
from research_intel.core.cli_envelope import emit_result
from research_intel.core.cli_helpers import emit_permission_error
from research_intel.core.io_utils import (
    load_structured_input,
    sha256_bytes,
    sha256_file,
    write_json,
)
from research_intel.core.provenance import record_event
from research_intel.core.workspace import Workspace
from research_intel.export.stats import cohen_kappa, holm, mcnemar_test, wilson_ci
from research_intel.export.stats_agreement import (
    KAPPA_PREVALENCE_PARADOX_WARNING,
    gwet_ac1,
    pabak,
)
from research_intel.export.stats_extended import (
    AlternativeTwoSample,
    MannWhitneyMethod,
    PowerAlternative,
    anova_oneway,
    cronbach_alpha,
    kruskal_wallis,
    mann_whitney_u,
    power_two_sample_t,
    t_test_two_sample,
)
from research_intel.schemas.common import CliMessage, ExitCode


def _parse_two_sample_alt(raw: Any) -> AlternativeTwoSample:
    val = str(raw)
    if val == "two-sided":
        return "two-sided"
    if val == "less":
        return "less"
    if val == "greater":
        return "greater"
    raise ValueError(
        f"Unsupported alternative {raw!r}; expected 'two-sided', 'less', or 'greater'."
    )


def _parse_mw_method(raw: Any) -> MannWhitneyMethod:
    val = str(raw)
    if val == "auto":
        return "auto"
    if val == "exact":
        return "exact"
    if val == "asymptotic":
        return "asymptotic"
    raise ValueError(f"Unsupported method {raw!r}; expected 'auto', 'exact', or 'asymptotic'.")


def _parse_power_alt(raw: Any) -> PowerAlternative:
    val = str(raw)
    if val == "two-sided":
        return "two-sided"
    if val == "one-sided":
        return "one-sided"
    raise ValueError(f"Unsupported alternative {raw!r}; expected 'two-sided' or 'one-sided'.")


def _try_open_workspace(explicit: str | None) -> tuple[Workspace | None, str | None]:
    if explicit is not None:
        try:
            return Workspace.open(explicit), None
        except FileNotFoundError as exc:
            return None, str(exc)
    root = Workspace.find_root()
    return (Workspace(root), None) if root is not None else (None, None)


def _missing_subcommand(args: argparse.Namespace) -> int:
    return emit_result(
        "ri stats",
        ok=False,
        exit_code=ExitCode.USAGE_ERROR,
        as_json=bool(getattr(args, "json", False)),
        errors=[
            CliMessage(
                code="MISSING_SUBCOMMAND",
                message=(
                    "Specify a stats subcommand: 'wilson', 'ttest', 'mannwhitney', 'anova', "
                    "'kruskal', 'kappa', 'alpha', 'power', 'holm', or 'mcnemar'."
                ),
            )
        ],
    )


def _require_dict(payload: Any, test_name: str) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError(f"Input payload for 'ri stats {test_name}' must be a JSON object.")
    return payload


def _pick_first(obj: dict[str, Any], *keys: str, required: bool = True) -> Any:
    for key in keys:
        if key in obj and obj[key] is not None:
            return obj[key]
    if required:
        joined = " / ".join(repr(k) for k in keys)
        raise ValueError(f"Missing required field {joined} in input payload.")
    return None


def _extract_groups(payload: Any, test_name: str) -> tuple[list[list[float]], list[str] | None]:
    if isinstance(payload, list):
        return payload, None
    obj = _require_dict(payload, test_name)
    raw_groups = _pick_first(obj, "groups", "samples")
    if isinstance(raw_groups, dict):
        names = [str(k) for k in raw_groups]
        return list(raw_groups.values()), names
    if isinstance(raw_groups, list):
        return raw_groups, None
    raise ValueError(
        "'groups' must be a list of numeric arrays or an object mapping names to arrays."
    )


def _run_stat_command(
    args: argparse.Namespace,
    *,
    test_name: str,
    compute_fn: Any,
) -> int:
    command = f"ri stats {test_name}"
    as_json = bool(getattr(args, "json", False))

    ws, ws_err = _try_open_workspace(getattr(args, "workspace", None))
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
                    remediation="Run 'ri init' or pass a valid '--workspace <dir>'.",
                )
            ],
        )

    ws_id: str | None = None
    locale = None
    if ws is not None:
        try:
            cfg = ws.load_config()
            ws_id = cfg.workspace_id
            locale = cfg.locale
        except (ValidationError, ValueError) as exc:
            return emit_result(
                command,
                ok=False,
                exit_code=ExitCode.USAGE_ERROR,
                as_json=as_json,
                errors=[
                    CliMessage(
                        code="WORKSPACE_SCHEMA_ERROR",
                        message=f"Invalid workspace.json at {ws.config_path}: {exc}",
                        remediation="Inspect workspace.json or run 'ri doctor --fix'.",
                    )
                ],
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

    try:
        result: dict[str, Any] = compute_fn(payload)
    except (ValueError, TypeError, KeyError) as exc:
        return emit_result(
            command,
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=ws_id,
            locale=locale,
            errors=[CliMessage(code="STATS_COMPUTATION_ERROR", message=str(exc))],
        )

    warnings: list[CliMessage] = []
    extra_warnings = result.pop("_cli_warnings", None)
    if isinstance(extra_warnings, list):
        for item in extra_warnings:
            if isinstance(item, CliMessage):
                warnings.append(item)
            elif isinstance(item, dict):
                warnings.append(
                    CliMessage(
                        code=str(item.get("code") or "STATS_WARNING"),
                        message=str(item.get("message") or item.get("code") or "Stats warning"),
                        details={
                            k: v
                            for k, v in item.items()
                            if k not in {"code", "message"} and v is not None
                        },
                    )
                )
    if isinstance(payload, dict) and (
        payload.get("data_origin") == "synthetic_demo" or payload.get("synthetic") is True
    ):
        result["data_origin"] = "synthetic_demo"
        warnings.append(
            CliMessage(
                code="SYNTHETIC_DATA_WARNING",
                message=(
                    "Input is marked as synthetic_demo; do not report these statistics as "
                    "real empirical results."
                ),
            )
        )

    # Enforce strict RFC-8259 finite JSON serialization before writing/provenance (AUD-018)
    try:
        canonical_result_json = json.dumps(
            result, sort_keys=True, ensure_ascii=False, allow_nan=False
        )
    except ValueError as exc:
        return emit_result(
            command,
            ok=False,
            exit_code=ExitCode.ERROR,
            as_json=as_json,
            workspace_id=ws_id,
            locale=locale,
            errors=[
                CliMessage(
                    code="NON_FINITE_STATS_OUTPUT",
                    message=f"Statistical output contains non-finite JSON values: {exc}",
                )
            ],
        )

    out_path: Path | None = None
    out_written: str | None = None
    if args.out:
        out_path = Path(args.out).resolve()
        try:
            write_json(out_path, result)
        except PermissionError as exc:
            return emit_permission_error(
                command,
                exc,
                path=out_path,
                as_json=as_json,
                workspace_id=ws_id,
                locale=locale,
            )
        out_written = str(out_path)

    prov_id: str | None = None
    if ws is not None:
        in_sha = sha256_bytes(
            json.dumps(payload, sort_keys=True, ensure_ascii=False, allow_nan=False).encode(
                "utf-8"
            )
        )
        # AUD-061: hash the exact on-disk --out file before mutating in-memory result dict
        out_sha = (
            sha256_file(out_path)
            if out_path is not None
            else sha256_bytes(canonical_result_json.encode("utf-8"))
        )
        prov = record_event(
            ws,
            activity_type="statistical_analysis",
            tool_name=command,
            input_sha256=in_sha,
            output_sha256=out_sha,
            summary_note=f"Computed deterministic {test_name} statistical test.",
        )
        prov_id = prov.prov_id

    if out_written is not None:
        result["output_path"] = out_written

    return emit_result(
        command,
        ok=True,
        exit_code=ExitCode.OK,
        as_json=as_json,
        workspace_id=ws_id,
        locale=locale,
        provenance_event_id=prov_id,
        warnings=warnings,
        data=result,
    )


def _compute_wilson(payload: Any) -> dict[str, Any]:
    obj = _require_dict(payload, "wilson")
    successes = int(_pick_first(obj, "successes", "k"))
    n = int(_pick_first(obj, "n"))
    confidence = float(obj.get("confidence", 0.95))
    return asdict(wilson_ci(successes, n, confidence=confidence))


def _compute_ttest(payload: Any) -> dict[str, Any]:
    obj = _require_dict(payload, "ttest")
    a = _pick_first(obj, "a", "group_a", "x")
    b = _pick_first(obj, "b", "group_b", "y")
    equal_var = bool(obj.get("equal_var", False))
    confidence = float(obj.get("confidence", 0.95))
    alternative = _parse_two_sample_alt(obj.get("alternative", "two-sided"))
    return t_test_two_sample(
        a,
        b,
        equal_var=equal_var,
        confidence=confidence,
        alternative=alternative,
    )


def _compute_mannwhitney(payload: Any) -> dict[str, Any]:
    obj = _require_dict(payload, "mannwhitney")
    a = _pick_first(obj, "a", "group_a", "x")
    b = _pick_first(obj, "b", "group_b", "y")
    alternative = _parse_two_sample_alt(obj.get("alternative", "two-sided"))
    method = _parse_mw_method(obj.get("method", "auto"))
    return mann_whitney_u(
        a,
        b,
        alternative=alternative,
        method=method,
    )


def _compute_anova(payload: Any) -> dict[str, Any]:
    groups, names = _extract_groups(payload, "anova")
    res = anova_oneway(*groups)
    if names is not None:
        res["group_names"] = names
    return res


def _compute_kruskal(payload: Any) -> dict[str, Any]:
    groups, names = _extract_groups(payload, "kruskal")
    res = kruskal_wallis(*groups)
    if names is not None:
        res["group_names"] = names
    return res


def _compute_kappa(payload: Any) -> dict[str, Any]:
    obj = _require_dict(payload, "kappa")
    labels_a = _pick_first(obj, "labels_a", "rater_a", "a")
    labels_b = _pick_first(obj, "labels_b", "rater_b", "b")
    confidence = float(obj.get("confidence", 0.95))
    res = cohen_kappa(labels_a, labels_b, confidence=confidence)
    if isinstance(res.get("kappa_ci"), tuple):
        res["kappa_ci"] = list(res["kappa_ci"])
    if isinstance(res.get("kappa_ci95"), tuple):
        res["kappa_ci95"] = list(res["kappa_ci95"])

    pab = pabak(ratings_a=labels_a, ratings_b=labels_b)
    ac1 = gwet_ac1(ratings_a=labels_a, ratings_b=labels_b, confidence=confidence)
    ac1_95 = (
        ac1
        if math.isclose(confidence, 0.95, abs_tol=1e-12)
        else gwet_ac1(ratings_a=labels_a, ratings_b=labels_b, confidence=0.95)
    )
    res["pabak"] = {
        "pabak": pab["pabak"],
        "PI": pab["prevalence_index"],
        "BI": pab["bias_index"],
        "prevalence_index": pab["prevalence_index"],
        "bias_index": pab["bias_index"],
    }
    res["gwet_ac1"] = {
        "ac1": ac1["ac1"],
        "se": ac1["se"],
        "confidence": ac1["confidence"],
        "ci": [ac1["ci_low"], ac1["ci_high"]],
        "ci95": [ac1_95["ci_low"], ac1_95["ci_high"]],
    }

    if pab["q"] == 2:
        pi_val = pab["prevalence_index"]
        po_val = pab["observed_agreement"]
        kappa_val = pab["cohen_kappa"]
        ac1_val = ac1["ac1"]
        paradox_hit = bool(ac1["warnings"]) or (
            (pi_val is not None and abs(pi_val) >= 0.75)
            or (po_val >= 0.75 and (kappa_val is None or (ac1_val - kappa_val) >= 0.30))
            or (
                pi_val is not None
                and abs(pi_val) >= 0.50
                and (kappa_val is None or (po_val - kappa_val) >= 0.25)
            )
        )
        if paradox_hit:
            kappa_txt = "undefined" if kappa_val is None else f"{kappa_val:.3f}"
            pi_txt = "" if pi_val is None else f", prevalence index PI = {pi_val:.3f}"
            res["_cli_warnings"] = [
                {
                    "code": KAPPA_PREVALENCE_PARADOX_WARNING,
                    "message": (
                        f"High observed agreement (p_o = {po_val:.3f}) or skewed prevalence "
                        f"collides with low Cohen's kappa ({kappa_txt}){pi_txt}: report "
                        f"PABAK = {pab['pabak']:.3f} and Gwet's AC1 = {ac1_val:.3f} alongside "
                        "kappa."
                    ),
                    "observed_agreement": round(po_val, 6),
                    "cohen_kappa": None if kappa_val is None else round(kappa_val, 6),
                    "prevalence_index": None if pi_val is None else round(pi_val, 6),
                    "pabak": round(pab["pabak"], 6),
                    "gwet_ac1": round(ac1_val, 6),
                }
            ]
    return res


def _compute_holm(payload: Any) -> dict[str, Any]:
    if isinstance(payload, list):
        pvalues = payload
        alpha = 0.05
    else:
        obj = _require_dict(payload, "holm")
        pvalues = _pick_first(obj, "pvalues", "p_values")
        if not isinstance(pvalues, list):
            raise ValueError("'pvalues' must be a JSON list of probabilities in [0, 1].")
        alpha = float(obj.get("alpha", 0.05))
    rows = holm(pvalues, alpha=alpha)
    return {
        "method": "holm_bonferroni",
        "alpha": float(alpha),
        "m": len(rows),
        "rejected_count": sum(1 for row in rows if row["reject"]),
        "results": rows,
    }


def _require_nonneg_int(obj: dict[str, Any], key: str) -> int:
    val = _pick_first(obj, key)
    if isinstance(val, bool) or not isinstance(val, int):
        raise ValueError(f"'{key}' must be a non-negative integer; got {val!r}.")
    return val


def _compute_mcnemar(payload: Any) -> dict[str, Any]:
    obj = _require_dict(payload, "mcnemar")
    both_yes = _require_nonneg_int(obj, "both_yes")
    only_a = _require_nonneg_int(obj, "only_a")
    only_b = _require_nonneg_int(obj, "only_b")
    both_no = _require_nonneg_int(obj, "both_no")
    res = mcnemar_test(both_yes, only_a, only_b, both_no)
    return {
        "method": "mcnemar",
        "both_yes": both_yes,
        "only_a": only_a,
        "only_b": only_b,
        "both_no": both_no,
        **res,
    }


def _compute_alpha(payload: Any) -> dict[str, Any]:
    if isinstance(payload, list):
        return cronbach_alpha(payload)
    obj = _require_dict(payload, "alpha")
    matrix = _pick_first(obj, "matrix", "items", "data")
    confidence = float(obj.get("confidence", 0.95))
    return cronbach_alpha(matrix, confidence=confidence)


def _compute_power(payload: Any) -> dict[str, Any]:
    obj = _require_dict(payload, "power")
    effect_size_d = float(_pick_first(obj, "effect_size_d", "d"))
    alpha = float(obj.get("alpha", 0.05))
    power = float(obj.get("power", 0.80))
    ratio = float(obj.get("ratio", 1.0))
    alternative = _parse_power_alt(obj.get("alternative", "two-sided"))
    raw_n1 = obj.get("n1")
    raw_n2 = obj.get("n2")
    n1 = int(raw_n1) if raw_n1 is not None else None
    n2 = int(raw_n2) if raw_n2 is not None else None
    return power_two_sample_t(
        effect_size_d,
        alpha=alpha,
        power=power,
        ratio=ratio,
        alternative=alternative,
        n1=n1,
        n2=n2,
    )


def _make_handler(test_name: str, compute_fn: Any):
    def _handler(args: argparse.Namespace) -> int:
        return _run_stat_command(args, test_name=test_name, compute_fn=compute_fn)

    return _handler


def _add_io_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--input", default=None, help="UTF-8 JSON/YAML input file path (or '-').")
    parser.add_argument("--stdin", action="store_true", help="Read UTF-8 JSON/YAML from stdin.")
    parser.add_argument("--out", default=None, help="Optional output JSON file path.")


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Register ``ri stats`` subcommands (wilson..power, holm, mcnemar)."""
    p_stats = subparsers.add_parser(
        "stats",
        parents=[GLOBAL_PARENT_PARSER],
        help="Deterministic scipy/numpy statistical tests via --input FILE or --stdin.",
    )
    p_stats.set_defaults(handler=_missing_subcommand)
    sub = p_stats.add_subparsers(
        dest="stats_action",
        metavar="<wilson|ttest|mannwhitney|anova|kruskal|kappa|alpha|power|holm|mcnemar>",
    )

    specs: tuple[tuple[str, str, Any], ...] = (
        ("wilson", "Wilson (1927) binomial proportion confidence interval.", _compute_wilson),
        ("ttest", "Two-sample Welch/Student t-test with Cohen's d, Hedges' g, CI.", _compute_ttest),
        (
            "mannwhitney",
            "Mann-Whitney U test with rank-biserial correlation r.",
            _compute_mannwhitney,
        ),
        ("anova", "One-way ANOVA with eta-squared and omega-squared.", _compute_anova),
        ("kruskal", "Kruskal-Wallis H test with epsilon-squared.", _compute_kruskal),
        (
            "kappa",
            "Cohen's kappa with PABAK (PI/BI), Gwet's AC1 (95%% CI), and paradox warning.",
            _compute_kappa,
        ),
        ("alpha", "Cronbach's alpha internal consistency with Feldt CI.", _compute_alpha),
        ("power", "Two-sample t-test power & required sample size via nct.", _compute_power),
        (
            "holm",
            "Holm-Bonferroni (1979) step-down multiple-testing p-value adjustment.",
            _compute_holm,
        ),
        (
            "mcnemar",
            "Paired binary McNemar (1947) test (exact binomial when discordant < 25).",
            _compute_mcnemar,
        ),
    )

    for name, help_text, fn in specs:
        p = sub.add_parser(name, parents=[GLOBAL_PARENT_PARSER], help=help_text)
        _add_io_args(p)
        p.set_defaults(handler=_make_handler(name, fn))
