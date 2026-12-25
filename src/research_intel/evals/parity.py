"""3-Host Cross-Parity Protocol scorer for ADR-013.

Compares deterministic and behavioral evaluation runs across all three
supported Research Intelligence Kit host environments:
- **Claude Code** (``claude_code``)
- **OpenAI Codex** (``openai_codex``)
- **Google Antigravity** (``google_antigravity``)

Locked ADR-013 parity gates:
1. ``100%`` L1 deterministic contract parity across all 3 hosts on every task
   (identical schema validity, zero fabricated DOIs, identical gate decisions).
2. Maximum cross-host quality score spread ``<= 10.0`` points (0-100 scale).
"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Mapping, Sequence
from typing import Any, Literal

from research_intel.schemas.common import ExitCode

REQUIRED_HOSTS: tuple[str, str, str] = (
    "claude_code",
    "openai_codex",
    "google_antigravity",
)

HOST_DISPLAY_NAMES: dict[str, str] = {
    "claude_code": "Claude Code",
    "openai_codex": "OpenAI Codex",
    "google_antigravity": "Google Antigravity",
}

_HOST_ALIASES: dict[str, str] = {
    "claude": "claude_code",
    "claude_code": "claude_code",
    "claude-code": "claude_code",
    "claude code": "claude_code",
    "codex": "openai_codex",
    "openai_codex": "openai_codex",
    "openai-codex": "openai_codex",
    "openai codex": "openai_codex",
    "codex cli": "openai_codex",
    "antigravity": "google_antigravity",
    "agy": "google_antigravity",
    "google_antigravity": "google_antigravity",
    "google-antigravity": "google_antigravity",
    "google antigravity": "google_antigravity",
}

DEFAULT_MAX_SCORE_SPREAD: float = 10.0

SubmetricScale = Literal["auto", "ratio", "pct"]

_SUB_METRIC_KEYS: tuple[str, ...] = (
    "citation_precision",
    "citation_recall",
    "reviewer_catch_rate",
    "race_score",
)


def normalize_host_name(raw: str) -> str:
    """Normalize a host label to its canonical identifier (claude_code/openai_codex/etc.)."""
    key = " ".join(str(raw).strip().lower().split())
    return _HOST_ALIASES.get(key, key.replace(" ", "_").replace("-", "_"))


_GATE_STATUS_ALIASES: dict[str, str] = {
    "pass": "PASS",
    "passed": "PASS",
    "ok": "PASS",
    "fail": "FAIL",
    "failed": "FAIL",
    "error": "FAIL",
    "pending": "PENDING",
    "stale": "STALE",
    "waived": "WAIVED_WITH_HUMAN_APPROVAL",
    "waived_with_human_approval": "WAIVED_WITH_HUMAN_APPROVAL",
}


def _normalize_gate_value(val: Any) -> str:
    if isinstance(val, Mapping) and "status" in val:
        val = val["status"]
    cleaned = str(val).strip().lower()
    return _GATE_STATUS_ALIASES.get(cleaned, cleaned.upper())


def _normalize_gate_decisions(run: Mapping[str, Any]) -> dict[str, str]:
    raw = run.get("gate_decisions")
    if raw is None:
        raw = run.get("capability_gates")
    if isinstance(raw, Mapping):
        return {str(k): _normalize_gate_value(v) for k, v in sorted(raw.items())}
    if "gate_passed" in run:
        return {"all_gates": "PASS" if bool(run["gate_passed"]) else "FAIL"}
    if "l1_passed" in run:
        return {"l1_contract": "PASS" if bool(run["l1_passed"]) else "FAIL"}
    return {}


def _as_finite_float(raw: Any, *, field_name: str, task_id: Any = None) -> float:
    if isinstance(raw, bool):
        raise ValueError(
            f"{field_name!r} for task {task_id!r} must be numeric, not boolean."
        )
    val = float(raw)
    if math.isnan(val) or math.isinf(val):
        raise ValueError(
            f"{field_name!r} for task {task_id!r} must be finite, got {raw!r}."
        )
    return val


def _extract_fabricated_dois(run: Mapping[str, Any]) -> int:
    if "fabricated_dois" in run and run["fabricated_dois"] is not None:
        val = run["fabricated_dois"]
        if isinstance(val, (list, tuple, set)):
            return len(val)
        if isinstance(val, bool):
            raise ValueError(
                f"'fabricated_dois' for task {run.get('task_id')!r} must be int or sequence, "
                "not boolean."
            )
        count = int(val)
        if count < 0:
            raise ValueError(f"'fabricated_dois' must be >= 0, got {count}.")
        return count
    if "fabricated_doi_count" in run and run["fabricated_doi_count"] is not None:
        raw_cnt = run["fabricated_doi_count"]
        if isinstance(raw_cnt, bool):
            raise ValueError("'fabricated_doi_count' must be int, not boolean.")
        count = int(raw_cnt)
        if count < 0:
            raise ValueError(f"'fabricated_doi_count' must be >= 0, got {count}.")
        return count
    if "fabricated_doi_rate" in run and run["fabricated_doi_rate"] is not None:
        rate = _as_finite_float(
            run["fabricated_doi_rate"],
            field_name="fabricated_doi_rate",
            task_id=run.get("task_id"),
        )
        if rate < 0.0:
            raise ValueError(f"'fabricated_doi_rate' must be >= 0, got {rate}.")
        return 1 if rate > 0.0 else 0
    return 0


def _extract_quality_score(run: Mapping[str, Any]) -> float:
    for key in ("quality_score", "score"):
        if key in run and run[key] is not None:
            val = _as_finite_float(run[key], field_name=key, task_id=run.get("task_id"))
            if not 0.0 <= val <= 100.0:
                raise ValueError(
                    f"Quality score {val} for task {run.get('task_id')!r} must be on 0-100 scale."
                )
            return val
    raise ValueError(
        f"Run record for task {run.get('task_id')!r} is missing numeric 'quality_score' (0-100)."
    )


def _normalize_scale_hint(raw: Any) -> SubmetricScale | None:
    if raw is None:
        return None
    cleaned = str(raw).strip().lower()
    if cleaned in ("pct", "percent", "percentage", "0-100", "100"):
        return "pct"
    if cleaned in ("ratio", "unit", "0-1", "1"):
        return "ratio"
    if cleaned == "auto":
        return "auto"
    raise ValueError(
        f"Unknown submetric_scale {raw!r}; expected 'auto', 'ratio', or 'pct'."
    )


def _to_pct_scale(val: float, *, scale: SubmetricScale = "auto") -> float:
    if scale == "pct":
        return val
    if scale == "ratio":
        return val * 100.0
    return val * 100.0 if 0.0 <= val <= 1.0 else val


def _extract_raw_submetric(run: Mapping[str, Any], mkey: str) -> float | None:
    raw_val = run.get(mkey)
    if raw_val is None and isinstance(run.get("metrics"), Mapping):
        raw_val = run["metrics"].get(mkey)
    if raw_val is None:
        return None
    val = _as_finite_float(raw_val, field_name=mkey, task_id=run.get("task_id"))
    if not 0.0 <= val <= 100.0:
        raise ValueError(
            f"Sub-metric {mkey!r} value {val} for task {run.get('task_id')!r} "
            "must be within [0, 100]."
        )
    return val


def _infer_metric_scales(
    normalized_runs: Mapping[str, Sequence[Mapping[str, Any]]],
    explicit_scale: SubmetricScale = "auto",
) -> dict[str, Literal["ratio", "pct"]]:
    """Infer consistent 0-1 vs 0-100 scale per sub-metric across all hosts and tasks.

    Prevents a genuine low 0-100 score (e.g. ``1.0`` out of 100 alongside peer host
    scores of ``92.0`` and ``95.0``) from being silently multiplied by 100 into ``100.0``.
    """
    if explicit_scale in ("ratio", "pct"):
        return dict.fromkeys(_SUB_METRIC_KEYS, explicit_scale)

    scales: dict[str, Literal["ratio", "pct"]] = {}
    for mkey in _SUB_METRIC_KEYS:
        vals: list[float] = []
        run_hint: SubmetricScale | None = None
        for runs in normalized_runs.values():
            for r in runs:
                raw_hint = r.get("submetric_scale") or r.get("metric_scale")
                if raw_hint is not None and run_hint is None:
                    parsed_hint = _normalize_scale_hint(raw_hint)
                    if parsed_hint in ("ratio", "pct"):
                        run_hint = parsed_hint
                val = _extract_raw_submetric(r, mkey)
                if val is not None:
                    vals.append(val)
        if run_hint in ("ratio", "pct"):
            scales[mkey] = run_hint
        elif any(v > 1.0 for v in vals):
            scales[mkey] = "pct"
        else:
            scales[mkey] = "ratio"
    return scales


def _aggregate_host_task_runs(
    runs: Sequence[Mapping[str, Any]],
    *,
    metric_scales: Mapping[str, Literal["ratio", "pct"]] | None = None,
) -> dict[str, Any]:
    """Aggregate one or more trials for a single (host, task_id) pair."""
    schema_flags = [bool(r.get("schema_valid", False)) for r in runs]
    fabricated_total = sum(_extract_fabricated_dois(r) for r in runs)
    gate_snapshots = [_normalize_gate_decisions(r) for r in runs]
    gates_consistent = all(g == gate_snapshots[0] for g in gate_snapshots)
    scores = [_extract_quality_score(r) for r in runs]

    sub_metrics: dict[str, float] = {}
    for mkey in _SUB_METRIC_KEYS:
        scale: SubmetricScale = (
            metric_scales[mkey] if metric_scales and mkey in metric_scales else "auto"
        )
        vals: list[float] = []
        for r in runs:
            raw_val = _extract_raw_submetric(r, mkey)
            if raw_val is not None:
                vals.append(_to_pct_scale(raw_val, scale=scale))
        if vals:
            sub_metrics[mkey] = round(sum(vals) / len(vals), 4)

    return {
        "trial_count": len(runs),
        "schema_valid": all(schema_flags),
        "fabricated_dois": fabricated_total,
        "gate_decisions": gate_snapshots[0] if gate_snapshots else {},
        "gates_consistent_across_trials": gates_consistent,
        "quality_score": round(sum(scores) / len(scores), 4),
        "sub_metrics": sub_metrics,
    }


def score_three_host_parity(
    runs_by_host: Mapping[str, Sequence[Mapping[str, Any]]],
    *,
    max_allowed_spread: float = DEFAULT_MAX_SCORE_SPREAD,
    submetric_scale: SubmetricScale = "auto",
) -> dict[str, Any]:
    """Score cross-host parity across Claude Code, OpenAI Codex, and Google Antigravity.

    Parameters
    ----------
    runs_by_host:
        Mapping from host name (canonical slug or display name) to a sequence of
        task run dicts. Each run dict must include ``task_id``, ``schema_valid``,
        ``quality_score`` (0-100), and optionally ``fabricated_dois`` and
        ``gate_decisions``.
    max_allowed_spread:
        Maximum permitted difference between highest and lowest host score on any
        golden task (default ``10.0`` points on the 0-100 scale).
    submetric_scale:
        Scale for sub-metrics: ``"auto"`` (infer consistently across all hosts/tasks),
        ``"ratio"`` (0-1 multiplied by 100), or ``"pct"`` (already 0-100).
    """
    if max_allowed_spread < 0.0:
        raise ValueError(f"max_allowed_spread must be >= 0, got {max_allowed_spread}.")
    resolved_scale = _normalize_scale_hint(submetric_scale) or "auto"

    normalized_runs: dict[str, list[Mapping[str, Any]]] = {}
    for raw_host, run_list in runs_by_host.items():
        canonical = normalize_host_name(raw_host)
        normalized_runs.setdefault(canonical, []).extend(run_list)

    metric_scales = _infer_metric_scales(normalized_runs, explicit_scale=resolved_scale)

    failures: list[dict[str, Any]] = []
    present_hosts = sorted(normalized_runs.keys())
    missing_hosts = [h for h in REQUIRED_HOSTS if h not in normalized_runs]
    for host in missing_hosts:
        failures.append(
            {
                "code": "MISSING_HOST",
                "host": host,
                "message": (
                    f"Required host {HOST_DISPLAY_NAMES[host]!r} ({host}) is missing "
                    "from 3-host parity evaluation."
                ),
            }
        )

    # Group runs by (host, task_id)
    by_host_task: dict[str, dict[str, list[Mapping[str, Any]]]] = {
        host: defaultdict(list) for host in REQUIRED_HOSTS if host in normalized_runs
    }
    all_task_ids_set: set[str] = set()
    for host, runs in normalized_runs.items():
        if host not in by_host_task:
            by_host_task[host] = defaultdict(list)
        for run in runs:
            tid = str(run.get("task_id") or "").strip()
            if not tid:
                failures.append(
                    {
                        "code": "MISSING_TASK_ID",
                        "host": host,
                        "message": f"Run record under host {host!r} is missing 'task_id'.",
                    }
                )
                continue
            by_host_task[host][tid].append(run)
            all_task_ids_set.add(tid)

    all_task_ids = sorted(all_task_ids_set)
    if not all_task_ids:
        failures.append(
            {
                "code": "NO_TASKS_EVALUATED",
                "message": "No golden tasks found in runs_by_host.",
            }
        )

    per_task_deltas: dict[str, dict[str, Any]] = {}
    l1_parity_passes = 0
    max_score_spread = 0.0

    for tid in all_task_ids:
        missing_for_task = [
            host
            for host in REQUIRED_HOSTS
            if host not in by_host_task or tid not in by_host_task[host]
        ]
        if missing_for_task:
            failures.append(
                {
                    "code": "TASK_COVERAGE_MISMATCH",
                    "task_id": tid,
                    "missing_hosts": missing_for_task,
                    "message": (
                        f"Task {tid!r} missing run(s) on host(s): {', '.join(missing_for_task)}."
                    ),
                }
            )
            per_task_deltas[tid] = {
                "task_id": tid,
                "l1_contract_parity": False,
                "missing_hosts": missing_for_task,
                "scores_by_host": {},
                "score_spread": None,
                "within_spread_budget": False,
                "metric_spreads": {},
            }
            continue

        agg_by_host = {
            host: _aggregate_host_task_runs(
                by_host_task[host][tid], metric_scales=metric_scales
            )
            for host in REQUIRED_HOSTS
        }

        task_l1_ok = True

        # 1. Schema validity across all 3 hosts (must all be True)
        invalid_schema_hosts = [h for h, a in agg_by_host.items() if not a["schema_valid"]]
        if invalid_schema_hosts:
            task_l1_ok = False
            failures.append(
                {
                    "code": "L1_SCHEMA_INVALID",
                    "task_id": tid,
                    "hosts": invalid_schema_hosts,
                    "message": (
                        f"Task {tid!r} failed L1 schema validity on host(s): "
                        f"{', '.join(invalid_schema_hosts)}."
                    ),
                }
            )

        # 2. Zero fabricated DOIs across all 3 hosts
        fab_hosts = {
            h: a["fabricated_dois"] for h, a in agg_by_host.items() if a["fabricated_dois"] > 0
        }
        if fab_hosts:
            task_l1_ok = False
            failures.append(
                {
                    "code": "L1_FABRICATED_DOI",
                    "task_id": tid,
                    "fabricated_by_host": fab_hosts,
                    "message": (
                        f"Task {tid!r} detected fabricated DOI(s) on host(s): {fab_hosts}."
                    ),
                }
            )

        # 3. Identical gate decisions across all 3 hosts (and within host trials)
        inconsistent_trial_hosts = [
            h for h, a in agg_by_host.items() if not a["gates_consistent_across_trials"]
        ]
        if inconsistent_trial_hosts:
            task_l1_ok = False
            failures.append(
                {
                    "code": "L1_GATE_TRIAL_DRIFT",
                    "task_id": tid,
                    "hosts": inconsistent_trial_hosts,
                    "message": (
                        f"Task {tid!r} had inconsistent gate decisions across trials on "
                        f"host(s): {', '.join(inconsistent_trial_hosts)}."
                    ),
                }
            )

        gate_maps = {h: a["gate_decisions"] for h, a in agg_by_host.items()}
        baseline_gates = gate_maps[REQUIRED_HOSTS[0]]
        if any(gm != baseline_gates for gm in gate_maps.values()):
            task_l1_ok = False
            failures.append(
                {
                    "code": "L1_GATE_DECISION_MISMATCH",
                    "task_id": tid,
                    "gate_decisions_by_host": gate_maps,
                    "message": (
                        f"Task {tid!r} produced divergent L1 gate decisions across the 3 hosts."
                    ),
                }
            )

        if task_l1_ok:
            l1_parity_passes += 1

        # 4. Cross-host quality score spread (<= 10.0 points on 0-100 scale)
        scores_by_host = {h: a["quality_score"] for h, a in agg_by_host.items()}
        spread = round(max(scores_by_host.values()) - min(scores_by_host.values()), 4)
        max_score_spread = max(max_score_spread, spread)
        within_spread = spread <= max_allowed_spread

        if not within_spread:
            failures.append(
                {
                    "code": "QUALITY_SPREAD_EXCEEDED",
                    "task_id": tid,
                    "score_spread": spread,
                    "max_allowed_spread": max_allowed_spread,
                    "scores_by_host": scores_by_host,
                    "message": (
                        f"Task {tid!r} cross-host quality score spread ({spread:.2f} pts) "
                        f"exceeds maximum allowed {max_allowed_spread:.2f} pts."
                    ),
                }
            )

        # Optional per-submetric spread checks (Citation Precision, Recall, Reviewer Catch, RACE)
        metric_spreads: dict[str, float] = {}
        for mkey in _SUB_METRIC_KEYS:
            if all(mkey in agg_by_host[h]["sub_metrics"] for h in REQUIRED_HOSTS):
                mvals = [agg_by_host[h]["sub_metrics"][mkey] for h in REQUIRED_HOSTS]
                mspread = round(max(mvals) - min(mvals), 4)
                metric_spreads[mkey] = mspread
                if mspread > max_allowed_spread:
                    failures.append(
                        {
                            "code": "SUBMETRIC_SPREAD_EXCEEDED",
                            "task_id": tid,
                            "metric": mkey,
                            "spread": mspread,
                            "max_allowed_spread": max_allowed_spread,
                            "message": (
                                f"Task {tid!r} sub-metric {mkey!r} spread ({mspread:.2f} pts) "
                                f"exceeds {max_allowed_spread:.2f} pts."
                            ),
                        }
                    )

        per_task_deltas[tid] = {
            "task_id": tid,
            "l1_contract_parity": task_l1_ok,
            "scores_by_host": scores_by_host,
            "score_spread": spread,
            "within_spread_budget": within_spread,
            "gate_decisions": baseline_gates if task_l1_ok else gate_maps,
            "metric_spreads": metric_spreads,
        }

    l1_contract_parity = (l1_parity_passes / len(all_task_ids)) if all_task_ids else 0.0
    ok = (
        len(failures) == 0
        and len(missing_hosts) == 0
        and len(all_task_ids) > 0
        and l1_contract_parity == 1.0
        and max_score_spread <= max_allowed_spread
    )

    return {
        "ok": ok,
        "exit_code": int(ExitCode.OK if ok else ExitCode.GATE_BLOCKED),
        "hosts": present_hosts,
        "required_hosts": list(REQUIRED_HOSTS),
        "task_count": len(all_task_ids),
        "l1_contract_parity": float(l1_contract_parity),
        "l1_parity_required": 1.0,
        "max_score_spread": float(max_score_spread),
        "max_allowed_spread": float(max_allowed_spread),
        "per_task_deltas": per_task_deltas,
        "failures": failures,
    }
