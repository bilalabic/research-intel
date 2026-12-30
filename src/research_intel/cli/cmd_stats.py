"""CLI commands for deterministic academic statistics: ``ri stats <test> (--input|--stdin)``."""

from __future__ import annotations

import argparse
import json
import math
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING, Any

from research_intel.cli.app import GLOBAL_PARENT_PARSER

if TYPE_CHECKING:
    from research_intel.core.workspace import Workspace
    from research_intel.export.meta_analysis import (
        BinaryMethod,
        MetaCiMethod,
        MetaMeasure,
        Tau2Estimator,
        TrimFillSide,
    )
    from research_intel.export.stats_extended import (
        AlternativeTwoSample,
        MannWhitneyMethod,
        PowerAlternative,
    )


def _require_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"'{name}' must be an integer (not bool); got {value!r}.")
    return value


def _require_float(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"'{name}' must be a finite real number (not bool); got {value!r}.")
    fval = float(value)
    if not math.isfinite(fval):
        raise ValueError(f"'{name}' must be finite (no NaN/Inf); got {value!r}.")
    return fval


def _require_bool(value: Any, name: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"'{name}' must be a boolean; got {value!r}.")
    return value


def _require_numeric_list(values: Any, name: str) -> list[float]:
    if not isinstance(values, list):
        raise ValueError(f"'{name}' must be a JSON array of finite numbers.")
    out: list[float] = []
    for idx, item in enumerate(values):
        if isinstance(item, bool) or not isinstance(item, (int, float)):
            raise ValueError(
                f"'{name}[{idx}]' must be a numeric value (not bool); got {item!r}."
            )
        out.append(float(item))
    return out


def _require_numeric_matrix(matrix: Any, name: str) -> list[list[float]]:
    if not isinstance(matrix, list):
        raise ValueError(f"'{name}' must be a 2D JSON array of numbers.")
    out: list[list[float]] = []
    for r_idx, row in enumerate(matrix):
        if not isinstance(row, list):
            raise ValueError(f"'{name}[{r_idx}]' must be a JSON array of numbers.")
        out.append(_require_numeric_list(row, f"{name}[{r_idx}]"))
    return out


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


def _parse_meta_measure(raw: Any) -> MetaMeasure:
    val = str(raw).strip().lower()
    if val == "auto":
        return "auto"
    if val == "generic":
        return "generic"
    if val == "smd":
        return "smd"
    if val == "md":
        return "md"
    if val == "log_or":
        return "log_or"
    if val == "log_rr":
        return "log_rr"
    if val == "rd":
        return "rd"
    if val == "fisher_z":
        return "fisher_z"
    raise ValueError(
        f"Unsupported measure {raw!r}; expected one of "
        "'auto', 'generic', 'smd', 'md', 'log_or', 'log_rr', 'rd', 'fisher_z'."
    )


def _parse_meta_estimator(raw: Any) -> Tau2Estimator:
    val = str(raw).strip().lower()
    if val == "dl":
        return "dl"
    if val == "pm":
        return "pm"
    if val == "reml":
        return "reml"
    if val == "sj":
        return "sj"
    raise ValueError(
        f"Unsupported estimator {raw!r}; expected 'dl', 'pm', 'reml', or 'sj'."
    )


def _parse_meta_ci(raw: Any) -> MetaCiMethod:
    val = str(raw).strip().lower()
    if val == "mkh":
        return "mkh"
    if val == "wald":
        return "wald"
    raise ValueError(f"Unsupported ci method {raw!r}; expected 'mkh' or 'wald'.")


def _parse_trimfill_side(raw: Any) -> TrimFillSide:
    val = str(raw).strip().lower()
    if val == "auto":
        return "auto"
    if val == "left":
        return "left"
    if val == "right":
        return "right"
    raise ValueError(f"Unsupported trimfill_side {raw!r}; expected 'auto', 'left', or 'right'.")


def _parse_binary_method(raw: Any) -> BinaryMethod:
    val = str(raw).strip().lower()
    if val == "ivw":
        return "ivw"
    if val == "mh":
        return "mh"
    if val == "peto":
        return "peto"
    raise ValueError(f"Unsupported binary_method {raw!r}; expected 'ivw', 'mh', or 'peto'.")


def _parse_moderators(raw: Any) -> list[str] | None:
    if raw is None:
        return None
    tokens: list[str] = []
    if isinstance(raw, str):
        tokens = [part.strip() for part in raw.split(",") if part.strip()]
    elif isinstance(raw, list):
        for item in raw:
            if not isinstance(item, str):
                raise ValueError(f"'moderators' entries must be strings; got {item!r}.")
            tokens.extend(part.strip() for part in item.split(",") if part.strip())
    else:
        raise ValueError("'moderators' must be a string or list of column names.")
    if not tokens:
        raise ValueError("'moderators' must contain at least one non-empty column name.")
    return tokens


def _try_open_workspace(explicit: str | None) -> tuple[Workspace | None, str | None]:
    from research_intel.core.workspace import Workspace

    if explicit is not None:
        try:
            return Workspace.open(explicit), None
        except FileNotFoundError as exc:
            return None, str(exc)
    root = Workspace.find_root()
    return (Workspace(root), None) if root is not None else (None, None)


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
        return _require_numeric_matrix(payload, "groups"), None
    obj = _require_dict(payload, test_name)
    raw_groups = _pick_first(obj, "groups", "samples")
    if isinstance(raw_groups, dict):
        names = [str(k) for k in raw_groups]
        vals = [_require_numeric_list(v, f"groups[{k!r}]") for k, v in raw_groups.items()]
        return vals, names
    if isinstance(raw_groups, list):
        return _require_numeric_matrix(raw_groups, "groups"), None
    raise ValueError(
        "'groups' must be a list of numeric arrays or an object mapping names to arrays."
    )


def _run_stat_command(
    args: argparse.Namespace,
    *,
    test_name: str,
    compute_fn: Any,
    pass_context: bool = False,
) -> int:
    from pydantic import ValidationError

    from research_intel.core.cli_envelope import emit_result
    from research_intel.core.cli_helpers import emit_permission_error
    from research_intel.core.io_utils import (
        load_structured_input,
        sha256_bytes,
        sha256_file,
        write_json,
    )
    from research_intel.core.provenance import record_event
    from research_intel.core.security import PathEscapeError
    from research_intel.schemas.common import CliMessage, ExitCode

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
        result: dict[str, Any] = (
            compute_fn(payload, args, locale) if pass_context else compute_fn(payload)
        )
    except PathEscapeError as exc:
        return emit_result(
            command,
            ok=False,
            exit_code=ExitCode.USAGE_ERROR,
            as_json=as_json,
            workspace_id=ws_id,
            locale=locale,
            errors=[CliMessage(code="PLOT_PATH_ERROR", message=str(exc))],
        )
    except PermissionError as exc:
        return emit_permission_error(
            command,
            exc,
            path=getattr(exc, "filename", None),
            as_json=as_json,
            workspace_id=ws_id,
            locale=locale,
        )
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
    from research_intel.core.stats_primitives import wilson_ci

    obj = _require_dict(payload, "wilson")
    successes = _require_int(_pick_first(obj, "successes", "k"), "successes")
    n = _require_int(_pick_first(obj, "n"), "n")
    confidence = _require_float(obj.get("confidence", 0.95), "confidence")
    return asdict(wilson_ci(successes, n, confidence=confidence))


def _compute_ttest(payload: Any) -> dict[str, Any]:
    from research_intel.export.stats_extended import t_test_two_sample

    obj = _require_dict(payload, "ttest")
    a = _require_numeric_list(_pick_first(obj, "a", "group_a", "x"), "a")
    b = _require_numeric_list(_pick_first(obj, "b", "group_b", "y"), "b")
    equal_var = _require_bool(obj.get("equal_var", False), "equal_var")
    confidence = _require_float(obj.get("confidence", 0.95), "confidence")
    alternative = _parse_two_sample_alt(obj.get("alternative", "two-sided"))
    return t_test_two_sample(
        a,
        b,
        equal_var=equal_var,
        confidence=confidence,
        alternative=alternative,
    )


def _compute_mannwhitney(payload: Any) -> dict[str, Any]:
    from research_intel.export.stats_extended import mann_whitney_u

    obj = _require_dict(payload, "mannwhitney")
    a = _require_numeric_list(_pick_first(obj, "a", "group_a", "x"), "a")
    b = _require_numeric_list(_pick_first(obj, "b", "group_b", "y"), "b")
    alternative = _parse_two_sample_alt(obj.get("alternative", "two-sided"))
    method = _parse_mw_method(obj.get("method", "auto"))
    return mann_whitney_u(
        a,
        b,
        alternative=alternative,
        method=method,
    )


def _compute_anova(payload: Any) -> dict[str, Any]:
    from research_intel.export.stats_extended import anova_oneway

    groups, names = _extract_groups(payload, "anova")
    res = anova_oneway(*groups)
    if names is not None:
        res["group_names"] = names
    return res


def _compute_kruskal(payload: Any) -> dict[str, Any]:
    from research_intel.export.stats_extended import kruskal_wallis

    groups, names = _extract_groups(payload, "kruskal")
    res = kruskal_wallis(*groups)
    if names is not None:
        res["group_names"] = names
    return res


def _compute_kappa(payload: Any) -> dict[str, Any]:
    from research_intel.core.stats_primitives import (
        KAPPA_PREVALENCE_PARADOX_WARNING,
        gwet_ac1,
        pabak,
    )
    from research_intel.export.stats import cohen_kappa

    obj = _require_dict(payload, "kappa")
    labels_a = _pick_first(obj, "labels_a", "rater_a", "a")
    labels_b = _pick_first(obj, "labels_b", "rater_b", "b")
    confidence = _require_float(obj.get("confidence", 0.95), "confidence")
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
        # R23-033: Gate paradox warning on actual kappa deflation (or undefined 0/0 kappa);
        # never flag perfect agreement (kappa == 1.000) as a "low kappa" paradox.
        kappa_deflated = (
            kappa_val is None
            or (po_val - kappa_val) >= 0.25
            or (ac1_val - kappa_val) >= 0.25
        )
        paradox_hit = bool(ac1["warnings"]) or (
            kappa_deflated
            and (
                (pi_val is not None and abs(pi_val) >= 0.75)
                or (po_val >= 0.75 and (kappa_val is None or (ac1_val - kappa_val) >= 0.30))
                or (
                    pi_val is not None
                    and abs(pi_val) >= 0.50
                    and (kappa_val is None or (po_val - kappa_val) >= 0.25)
                )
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
    from research_intel.export.stats import holm

    if isinstance(payload, list):
        pvalues = _require_numeric_list(payload, "pvalues")
        alpha = 0.05
    else:
        obj = _require_dict(payload, "holm")
        pvalues = _require_numeric_list(_pick_first(obj, "pvalues", "p_values"), "pvalues")
        alpha = _require_float(obj.get("alpha", 0.05), "alpha")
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
    from research_intel.export.stats import mcnemar_test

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
    from research_intel.export.stats_extended import cronbach_alpha

    if isinstance(payload, list):
        return cronbach_alpha(_require_numeric_matrix(payload, "matrix"))
    obj = _require_dict(payload, "alpha")
    matrix = _require_numeric_matrix(_pick_first(obj, "matrix", "items", "data"), "matrix")
    confidence = _require_float(obj.get("confidence", 0.95), "confidence")
    return cronbach_alpha(matrix, confidence=confidence)


def _compute_power(payload: Any) -> dict[str, Any]:
    from research_intel.export.stats_extended import power_two_sample_t

    obj = _require_dict(payload, "power")
    effect_size_d = _require_float(_pick_first(obj, "effect_size_d", "d"), "effect_size_d")
    alpha = _require_float(obj.get("alpha", 0.05), "alpha")
    power = _require_float(obj.get("power", 0.80), "power")
    ratio = _require_float(obj.get("ratio", 1.0), "ratio")
    alternative = _parse_power_alt(obj.get("alternative", "two-sided"))
    raw_n1 = obj.get("n1")
    raw_n2 = obj.get("n2")
    n1 = _require_int(raw_n1, "n1") if raw_n1 is not None else None
    n2 = _require_int(raw_n2, "n2") if raw_n2 is not None else None
    return power_two_sample_t(
        effect_size_d,
        alpha=alpha,
        power=power,
        ratio=ratio,
        alternative=alternative,
        n1=n1,
        n2=n2,
    )


def _compute_meta(
    payload: Any,
    args: argparse.Namespace,
    ws_locale: str | None,
) -> dict[str, Any]:
    from research_intel.export.meta_analysis import run_meta_analysis

    if isinstance(payload, list):
        studies: Any = payload
        obj: dict[str, Any] = {}
    else:
        obj = _require_dict(payload, "meta")
        studies = _pick_first(obj, "studies", "effects", "data")

    raw_measure = (
        args.measure
        if getattr(args, "measure", None) is not None
        else obj.get("measure", "auto")
    )
    raw_estimator = (
        args.estimator
        if getattr(args, "estimator", None) is not None
        else obj.get("estimator", "reml")
    )
    raw_ci = (
        args.ci
        if getattr(args, "ci", None) is not None
        else (obj.get("ci_method") if obj.get("ci_method") is not None else obj.get("ci", "mkh"))
    )
    raw_binary_method = (
        args.binary_method
        if getattr(args, "binary_method", None) is not None
        else obj.get("binary_method", "ivw")
    )
    raw_subgroup = (
        args.subgroup_col
        if getattr(args, "subgroup_col", None) is not None
        else obj.get("subgroup_col")
    )
    raw_moderators = (
        args.moderators
        if getattr(args, "moderators", None) is not None
        else obj.get("moderators")
    )
    raw_cluster = (
        args.cluster_col
        if getattr(args, "cluster_col", None) is not None
        else obj.get("cluster_col")
    )
    raw_rho = (
        args.rho
        if getattr(args, "rho", None) is not None
        else obj.get("rho", 0.6)
    )
    if getattr(args, "exclude_double_zero", False):
        exclude_double_zero = True
    elif "exclude_double_zero" in obj and obj["exclude_double_zero"] is not None:
        exclude_double_zero = _require_bool(obj["exclude_double_zero"], "exclude_double_zero")
    else:
        exclude_double_zero = False

    measure = _parse_meta_measure(raw_measure)
    estimator = _parse_meta_estimator(raw_estimator)
    ci_method = _parse_meta_ci(raw_ci)
    binary_method = _parse_binary_method(raw_binary_method)
    moderators = _parse_moderators(raw_moderators)
    subgroup_col = str(raw_subgroup).strip() if raw_subgroup is not None else None
    if subgroup_col == "":
        raise ValueError("'subgroup_col' must not be empty.")
    cluster_col = str(raw_cluster).strip() if raw_cluster is not None else None
    if cluster_col == "":
        raise ValueError("'cluster_col' must not be empty.")
    rho = _require_float(raw_rho, "rho")
    confidence = _require_float(obj.get("confidence", 0.95), "confidence")
    continuity_correction = _require_float(
        obj.get("continuity_correction", 0.5), "continuity_correction"
    )
    trimfill_side = _parse_trimfill_side(obj.get("trimfill_side", "auto"))

    res = run_meta_analysis(
        studies,
        measure=measure,
        estimator=estimator,
        ci_method=ci_method,
        confidence=confidence,
        continuity_correction=continuity_correction,
        trimfill_side=trimfill_side,
        subgroup_col=subgroup_col,
        moderators=moderators,
        binary_method=binary_method,
        exclude_double_zero=exclude_double_zero,
        cluster_col=cluster_col,
        rho=rho,
    )

    forest_out = getattr(args, "forest_out", None)
    funnel_out = getattr(args, "funnel_out", None)
    bubble_out = getattr(args, "bubble_out", None)
    if forest_out or funnel_out or bubble_out:
        from research_intel.export.meta_plots import (
            plot_meta_bubble,
            render_forest_plot,
            render_funnel_plot,
        )

        plot_locale = str(obj.get("locale") or ws_locale or "en")
        is_synthetic = bool(
            obj.get("data_origin") == "synthetic_demo" or obj.get("synthetic") is True
        )
        title_forest = obj.get("forest_title") or obj.get("title")
        title_funnel = obj.get("funnel_title") or obj.get("title")
        title_bubble = obj.get("bubble_title") or obj.get("title")
        if forest_out:
            res["forest_plot"] = render_forest_plot(
                res,
                forest_out,
                title=str(title_forest) if title_forest is not None else None,
                locale=plot_locale,
                synthetic=is_synthetic,
            )
        if funnel_out:
            res["funnel_plot"] = render_funnel_plot(
                res,
                funnel_out,
                title=str(title_funnel) if title_funnel is not None else None,
                locale=plot_locale,
                synthetic=is_synthetic,
            )
        if bubble_out:
            res["bubble_plot"] = plot_meta_bubble(
                res,
                bubble_out,
                title=str(title_bubble) if title_bubble is not None else None,
                locale=plot_locale,
                synthetic=is_synthetic,
            )

    if res.get("warnings"):
        res["_cli_warnings"] = list(res["warnings"])
    return res


def _make_handler(test_name: str, compute_fn: Any, *, pass_context: bool = False):
    def _handler(args: argparse.Namespace) -> int:
        return _run_stat_command(
            args, test_name=test_name, compute_fn=compute_fn, pass_context=pass_context
        )

    return _handler


def _add_io_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--input", default=None, help="UTF-8 JSON/YAML input file path (or '-').")
    parser.add_argument("--stdin", action="store_true", help="Read UTF-8 JSON/YAML from stdin.")
    parser.add_argument("--out", default=None, help="Optional output JSON file path.")


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Register ``ri stats`` subcommands (wilson..power, holm, mcnemar, meta)."""
    p_stats = subparsers.add_parser(
        "stats",
        parents=[GLOBAL_PARENT_PARSER],
        help=(
            "Run deterministic statistical tests (Wilson, Holm, McNemar, Kappa, t-test, ANOVA) "
            "and FE/RE meta-analysis with Forest/Funnel plots via --input FILE or --stdin."
        ),
    )

    def _missing_stats_subcommand(args: argparse.Namespace) -> int:
        from research_intel.core.cli_helpers import make_missing_subcommand_handler

        return make_missing_subcommand_handler(
            p_stats,
            "ri stats",
            valid_subcommands=(
                "wilson",
                "ttest",
                "mannwhitney",
                "anova",
                "kruskal",
                "kappa",
                "alpha",
                "power",
                "holm",
                "mcnemar",
                "meta",
            ),
        )(args)

    p_stats.set_defaults(handler=_missing_stats_subcommand)
    sub = p_stats.add_subparsers(
        dest="stats_action",
        metavar="<wilson|ttest|mannwhitney|anova|kruskal|kappa|alpha|power|holm|mcnemar|meta>",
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

    p_meta = sub.add_parser(
        "meta",
        parents=[GLOBAL_PARENT_PARSER],
        help=(
            "Deterministic FE/RE meta-analysis (DL/PM/REML/SJ, mKH/Wald, Q-profile, PI, "
            "Egger/Peters/Harbord/Pustejovsky-Rodgers/PET-PEESE/S-value/MFI, subgroups, "
            "meta-regression, MH/Peto, CHE-RVE, cumulative & OIS/RIS) + Forest/Funnel/Bubble plots."
        ),
    )
    _add_io_args(p_meta)
    p_meta.add_argument(
        "--measure",
        default=None,
        choices=("auto", "generic", "smd", "md", "log_or", "log_rr", "rd", "fisher_z"),
        help="Effect-size measure (default: auto-detect or payload 'measure').",
    )
    p_meta.add_argument(
        "--estimator",
        default=None,
        choices=("dl", "pm", "reml", "sj"),
        help="Between-study tau^2 estimator (default: reml or payload 'estimator').",
    )
    p_meta.add_argument(
        "--ci",
        default=None,
        choices=("mkh", "wald"),
        help="Random-effects CI method: modified Hartung-Knapp (mkh, default) or wald.",
    )
    p_meta.add_argument(
        "--subgroup-col",
        default=None,
        metavar="COL",
        help="Study field name for Borenstein-Higgins subgroup analysis & stratified Forest Plot.",
    )
    p_meta.add_argument(
        "--moderators",
        nargs="+",
        default=None,
        metavar="MOD",
        help="One or more moderator column names (space- or comma-separated) for meta-regression.",
    )
    p_meta.add_argument(
        "--binary-method",
        default=None,
        choices=("ivw", "mh", "peto"),
        help="Binary pooling method: ivw (default), Mantel-Haenszel (mh), or Peto (peto).",
    )
    p_meta.add_argument(
        "--exclude-double-zero",
        action="store_true",
        default=False,
        help="Exclude double-zero (a=0, c=0) binary trials from pooling.",
    )
    p_meta.add_argument(
        "--cluster-col",
        default=None,
        metavar="COL",
        help="Cluster ID field name for Pustejovsky-Tipton CHE-RVE (CR2 Satterthwaite).",
    )
    p_meta.add_argument(
        "--rho",
        type=float,
        default=None,
        metavar="RHO",
        help=(
            "Assumed within-cluster sampling correlation rho in [0, 1) for CHE-RVE (default: 0.6)."
        ),
    )
    p_meta.add_argument(
        "--forest-out",
        default=None,
        metavar="PATH",
        help="Optional output path/stem for Okabe-Ito Forest Plot bundle (PNG+SVG+CSV+JSON).",
    )
    p_meta.add_argument(
        "--funnel-out",
        default=None,
        metavar="PATH",
        help=(
            "Optional output path/stem for Contour-Enhanced Funnel Plot bundle "
            "(PNG+SVG+CSV+JSON)."
        ),
    )
    p_meta.add_argument(
        "--bubble-out",
        default=None,
        metavar="PATH",
        help=(
            "Optional output path/stem for Okabe-Ito Meta-Regression Bubble Plot bundle "
            "(PNG+SVG+CSV+JSON)."
        ),
    )
    p_meta.set_defaults(handler=_make_handler("meta", _compute_meta, pass_context=True))

