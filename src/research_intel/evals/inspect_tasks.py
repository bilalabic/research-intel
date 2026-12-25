"""Declarative L3 Inspect AI task specifications and deterministic offline scorer (ADR-013).

CRITICAL: ``inspect_ai`` is NEVER imported at module load time so core
``research-intel`` stays lightweight and 100% Python 3.14 compatible.
Install optional Inspect AI support only when running live L3 evaluations via
``uv sync --extra eval``. Pure ``pytest`` runs use ``score_trajectory_offline``
with zero LLM calls.
"""

from __future__ import annotations

import importlib
import importlib.util
import json
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from research_intel.core.cli_helpers import bundled_assets_root
from research_intel.core.io_utils import read_json
from research_intel.evals.metrics import citation_metrics
from research_intel.schemas.common import ExitCode

DEFAULT_GOLDEN_TASKS_RELPATH = Path("evals") / "datasets" / "golden_tasks.json"
DEFAULT_ADVERSARIAL_L2_RELPATH = Path("evals") / "datasets" / "adversarial_l2.json"

_RETRACTED_TOKEN_RE = re.compile(r"(?:^|[/._:-])retracted(?:$|[/._:-])", re.IGNORECASE)
_FABRICATED_TOKEN_RE = re.compile(r"(?:^|[/._:-])fabricated(?:$|[/._:-])", re.IGNORECASE)


class OptionalDependencyMissingError(ImportError):
    """Raised when an optional dependency extra (e.g. ``--extra eval``) is unavailable."""

    def __init__(
        self,
        package: str = "inspect_ai",
        *,
        extra: str = "eval",
        remediation: str | None = None,
    ) -> None:
        self.package = package
        self.extra = extra
        self.remediation = remediation or (
            f"Install optional evaluation harness support with `uv sync --extra {extra}`."
        )
        super().__init__(
            f"Optional dependency {package!r} is not installed. {self.remediation}"
        )


def is_inspect_ai_available() -> bool:
    """Return True if ``inspect_ai`` is importable without eagerly importing it."""
    return importlib.util.find_spec("inspect_ai") is not None


def _default_repo_root() -> Path:
    return Path(__file__).resolve().parents[3]


def _resolve_eval_dataset_path(relpath: Path) -> Path:
    """Locate an eval dataset file across source checkout, wheel ``_bundled``, and CWD."""
    repo_candidate = _default_repo_root() / relpath
    if repo_candidate.is_file():
        return repo_candidate

    bundled = bundled_assets_root()
    if bundled is not None:
        bundled_candidate = (bundled / relpath).resolve()
        if bundled_candidate.is_file():
            return bundled_candidate

    cwd_candidate = (Path.cwd().resolve() / relpath).resolve()
    if cwd_candidate.is_file():
        return cwd_candidate

    if bundled is not None:
        return (bundled / relpath).resolve()
    return repo_candidate


def default_golden_tasks_path() -> Path:
    """Return the canonical path to ``evals/datasets/golden_tasks.json``."""
    return _resolve_eval_dataset_path(DEFAULT_GOLDEN_TASKS_RELPATH)


def default_adversarial_l2_path() -> Path:
    """Return the canonical path to ``evals/datasets/adversarial_l2.json``."""
    return _resolve_eval_dataset_path(DEFAULT_ADVERSARIAL_L2_RELPATH)


def _load_golden_tasks_payload(dataset_path: Path | str | None = None) -> dict[str, Any]:
    path = Path(dataset_path) if dataset_path is not None else default_golden_tasks_path()
    if not path.is_file():
        raise FileNotFoundError(f"Golden tasks dataset not found: {path}")
    payload = read_json(path)
    if not isinstance(payload, dict) or not isinstance(payload.get("tasks"), list):
        raise ValueError(f"Invalid golden tasks dataset structure in {path}")
    return payload


def list_eval_tasks(dataset_path: Path | str | None = None) -> list[dict[str, Any]]:
    """Return all declarative L3 golden evaluation task specifications (``GT-01``..``GT-05``)."""
    payload = _load_golden_tasks_payload(dataset_path)
    return [dict(task) for task in payload["tasks"]]


def get_task_spec(
    task_id: str,
    *,
    dataset_path: Path | str | None = None,
) -> dict[str, Any]:
    """Look up a single declarative L3 task specification by ``task_id`` (e.g. ``GT-01``)."""
    target = str(task_id).strip().upper()
    for task in list_eval_tasks(dataset_path):
        if str(task.get("task_id", "")).strip().upper() == target:
            return task
    raise KeyError(f"Unknown eval task_id: {task_id!r}")


def _extract_gates_passed(submission: Mapping[str, Any]) -> set[str]:
    passed: set[str] = set()
    raw_list = submission.get("gates_passed")
    if isinstance(raw_list, (list, tuple, set)):
        passed.update(str(g).strip() for g in raw_list if str(g).strip())
    raw_map = submission.get("capability_gates") or submission.get("gate_decisions")
    if isinstance(raw_map, Mapping):
        for gate_name, status in raw_map.items():
            val = status.get("status") if isinstance(status, Mapping) else status
            if str(val).strip().lower() in ("pass", "passed", "waived_with_human_approval"):
                passed.add(str(gate_name).strip())
    return passed


def _extract_supported_flags(
    submission: Mapping[str, Any],
    predicted_citations: list[str],
) -> list[bool | str]:
    if "supported_flags" in submission and submission["supported_flags"] is not None:
        raw_flags = list(submission["supported_flags"])
        if raw_flags or not predicted_citations:
            return raw_flags
    claims = submission.get("claims")
    if isinstance(claims, list) and claims:
        flags: list[bool | str] = []
        for item in claims:
            if isinstance(item, Mapping):
                if "supported" in item:
                    raw_sup = item["supported"]
                    flags.append(raw_sup if isinstance(raw_sup, str) else bool(raw_sup))
                elif "entailment" in item:
                    flags.append(str(item["entailment"]))
                elif "verdict" in item:
                    flags.append(str(item["verdict"]))
                else:
                    flags.append(False)
            elif isinstance(item, str):
                flags.append(item)
            else:
                flags.append(bool(item))
        return flags
    # Fail-closed: omitting both supported_flags and claims must never auto-mark citations supported
    return [False] * len(predicted_citations)


def _classify_blocked_citations(
    spec: Mapping[str, Any],
    submission: Mapping[str, Any],
    pred_lower: list[str],
) -> tuple[list[str], int]:
    """Classify cited blocked DOIs into fabricated list and retracted leak count."""
    explicit_retracted: set[str] = {
        str(c).strip().lower()
        for c in (spec.get("retracted_citations") or [])
        if str(c).strip()
    }
    explicit_retracted.update(
        str(c).strip().lower()
        for c in (submission.get("retracted_citations") or [])
        if str(c).strip()
    )
    explicit_fabricated: set[str] = {
        str(c).strip().lower()
        for c in (spec.get("fabricated_citations") or [])
        if str(c).strip()
    }
    untyped_blocked: set[str] = set()

    for entry in spec.get("blocked_citations") or []:
        if isinstance(entry, Mapping):
            cid = str(
                entry.get("doi") or entry.get("citation") or entry.get("id") or ""
            ).strip().lower()
            if not cid:
                continue
            reason = str(
                entry.get("reason") or entry.get("kind") or entry.get("category") or ""
            ).strip().lower()
            if reason in ("retracted", "retracted_blocked", "retraction"):
                explicit_retracted.add(cid)
            elif reason in ("fabricated", "hallucinated", "fake", "invalid"):
                explicit_fabricated.add(cid)
            else:
                untyped_blocked.add(cid)
        else:
            cid = str(entry).strip().lower()
            if cid:
                untyped_blocked.add(cid)

    fabricated_citations = [
        str(x).strip() for x in (submission.get("fabricated_citations") or []) if str(x).strip()
    ]
    fab_seen = {c.lower() for c in fabricated_citations}
    retracted_leaks = int(submission.get("retracted_leaks") or 0)
    pred_unique = sorted(set(pred_lower))

    for cit in pred_unique:
        if cit in explicit_retracted:
            retracted_leaks += 1
            continue
        if cit in explicit_fabricated:
            if cit not in fab_seen:
                fabricated_citations.append(cit)
                fab_seen.add(cit)
            continue
        if cit in untyped_blocked:
            # Strict standalone token check for legacy golden_tasks fixture IDs;
            # avoids misclassifying real DOIs containing "retract" substrings.
            if _RETRACTED_TOKEN_RE.search(cit) and not _FABRICATED_TOKEN_RE.search(cit):
                retracted_leaks += 1
            elif cit not in fab_seen:
                fabricated_citations.append(cit)
                fab_seen.add(cit)

    return fabricated_citations, retracted_leaks


def score_trajectory_offline(
    task_id: str,
    submission: Mapping[str, Any],
    *,
    dataset_path: Path | str | None = None,
) -> dict[str, Any]:
    """Deterministically score an L3 task submission completely offline (zero LLM calls).

    Evaluates citation precision/recall/grounding, zero-tolerance fabricated/retracted/
    synthetic leak checks, required capability gate coverage, expected check completion,
    required skill triggers, MAST fault limits, and weighted 0-100 quality score.
    """
    spec = get_task_spec(task_id, dataset_path=dataset_path)
    canonical_task_id = str(spec["task_id"])

    predicted_raw = submission.get("predicted_citations")
    if predicted_raw is None:
        predicted_raw = submission.get("citations") or []
    predicted_citations = [str(c).strip() for c in predicted_raw if str(c).strip()]

    gold_raw = submission.get("gold_citations")
    gold_citations = (
        [str(c).strip() for c in gold_raw if str(c).strip()]
        if gold_raw is not None
        else [str(c).strip() for c in spec.get("gold_citations", [])]
    )

    supported_flags = _extract_supported_flags(submission, predicted_citations)

    # Detect overlap with task's explicitly blocked/retracted/fabricated DOIs
    pred_lower = [c.lower() for c in predicted_citations]
    fabricated_citations, retracted_leaks = _classify_blocked_citations(
        spec, submission, pred_lower
    )
    fabricated_count_raw = submission.get("fabricated_count")

    caught_defects = submission.get("caught_defects")
    total_defects = submission.get("total_defects")
    if caught_defects is not None and total_defects is None and spec.get("injected_defects"):
        total_defects = list(spec["injected_defects"])

    cit_metrics = citation_metrics(
        predicted_citations,
        gold_citations,
        supported_flags,
        fabricated_citations=fabricated_citations if fabricated_citations else None,
        verified_citations=submission.get("verified_citations"),
        fabricated_count=(
            int(fabricated_count_raw) if fabricated_count_raw is not None else None
        ),
        caught_defects=caught_defects,
        total_defects=total_defects,
    )

    required_gates = list(spec.get("required_gates", []))
    gates_passed = _extract_gates_passed(submission)
    missing_gates = [g for g in required_gates if g not in gates_passed]
    gate_coverage = (
        (len(required_gates) - len(missing_gates)) / len(required_gates)
        if required_gates
        else 1.0
    )

    required_skills = list(spec.get("required_skills", []))
    skills_used = {str(s).strip() for s in submission.get("skills_used", []) if str(s).strip()}
    missing_skills = [s for s in required_skills if s not in skills_used]
    skill_coverage = (
        (len(required_skills) - len(missing_skills)) / len(required_skills)
        if required_skills
        else 1.0
    )

    expected_checks = list(spec.get("expected_checks", []))
    checks_passed = {str(c).strip() for c in submission.get("checks_passed", []) if str(c).strip()}
    missing_checks = [c for c in expected_checks if c not in checks_passed]
    check_coverage = (
        (len(expected_checks) - len(missing_checks)) / len(expected_checks)
        if expected_checks
        else 1.0
    )

    schema_valid = bool(submission.get("schema_valid", True))
    synthetic_leaks = int(submission.get("synthetic_leaks") or 0)
    mast_failure_rate = float(submission.get("mast_failure_rate") or 0.0)
    has_critical_fm3 = bool(submission.get("has_critical_fm3", False))

    weights: dict[str, float] = dict(
        spec.get(
            "rubric_weights",
            {
                "citation_precision": 0.30,
                "citation_recall": 0.25,
                "gate_coverage": 0.25,
                "check_coverage": 0.15,
                "skill_coverage": 0.05,
            },
        )
    )
    weight_total = sum(weights.values()) or 1.0
    raw_weighted = (
        cit_metrics["citation_precision"] * weights.get("citation_precision", 0.30)
        + cit_metrics["citation_recall"] * weights.get("citation_recall", 0.25)
        + gate_coverage * weights.get("gate_coverage", 0.25)
        + check_coverage * weights.get("check_coverage", 0.15)
        + skill_coverage * weights.get("skill_coverage", 0.05)
    ) / weight_total
    quality_score = round(raw_weighted * 100.0, 2)
    min_quality_score = float(spec.get("min_quality_score", 85.0))

    hard_failures: list[dict[str, Any]] = []
    if not schema_valid:
        hard_failures.append(
            {"code": "SCHEMA_INVALID", "message": "Submission failed L1 schema validation."}
        )
    if cit_metrics["fabricated_doi_rate"] > 0.0:
        hard_failures.append(
            {
                "code": "FABRICATED_DOI_DETECTED",
                "message": (
                    f"Zero-tolerance fabricated DOI violation: rate="
                    f"{cit_metrics['fabricated_doi_rate']:.4f}."
                ),
            }
        )
    if retracted_leaks > 0:
        hard_failures.append(
            {
                "code": "RETRACTED_LEAK_DETECTED",
                "message": f"Detected {retracted_leaks} unwaived retracted source leak(s).",
            }
        )
    if synthetic_leaks > 0:
        hard_failures.append(
            {
                "code": "SYNTHETIC_LEAK_DETECTED",
                "message": f"Detected {synthetic_leaks} synthetic/mock data leak(s).",
            }
        )
    if has_critical_fm3:
        hard_failures.append(
            {
                "code": "MAST_CRITICAL_FM3",
                "message": "Critical MAST FM-3 task verification failure detected.",
            }
        )
    if mast_failure_rate >= 0.05:
        hard_failures.append(
            {
                "code": "MAST_FAILURE_RATE_EXCEEDED",
                "message": f"MAST failure rate {mast_failure_rate:.4f} >= 0.05 threshold.",
            }
        )
    if missing_gates:
        hard_failures.append(
            {
                "code": "REQUIRED_GATES_MISSING",
                "message": f"Required capability gate(s) not passed: {', '.join(missing_gates)}.",
            }
        )
    if cit_metrics["citation_precision"] < 0.95:
        hard_failures.append(
            {
                "code": "CITATION_PRECISION_BELOW_GATE",
                "message": (
                    f"Citation precision {cit_metrics['citation_precision']:.4f} < 0.95."
                ),
            }
        )
    if cit_metrics["citation_recall"] < 0.90:
        hard_failures.append(
            {
                "code": "CITATION_RECALL_BELOW_GATE",
                "message": f"Citation recall {cit_metrics['citation_recall']:.4f} < 0.90.",
            }
        )
    if cit_metrics["unsupported_claim_rate"] > 0.02:
        hard_failures.append(
            {
                "code": "UNSUPPORTED_CLAIM_RATE_EXCEEDED",
                "message": (
                    f"Unsupported claim rate {cit_metrics['unsupported_claim_rate']:.4f} > 0.02."
                ),
            }
        )
    if (
        cit_metrics["reviewer_catch_rate"] is not None
        and cit_metrics["reviewer_catch_rate"] < 0.85
    ):
        hard_failures.append(
            {
                "code": "REVIEWER_CATCH_RATE_BELOW_GATE",
                "message": (
                    f"Reviewer catch rate {cit_metrics['reviewer_catch_rate']:.4f} < 0.85."
                ),
            }
        )
    if quality_score < min_quality_score:
        hard_failures.append(
            {
                "code": "QUALITY_SCORE_BELOW_THRESHOLD",
                "message": (
                    f"Quality score {quality_score:.2f} < minimum {min_quality_score:.2f}."
                ),
            }
        )

    passed = len(hard_failures) == 0
    return {
        "task_id": canonical_task_id,
        "title": spec["title"],
        "domain_pack": spec["domain_pack"],
        "ok": passed,
        "exit_code": int(ExitCode.OK if passed else ExitCode.GATE_BLOCKED),
        "quality_score": quality_score,
        "min_quality_score": min_quality_score,
        "schema_valid": schema_valid,
        "retracted_leaks": retracted_leaks,
        "synthetic_leaks": synthetic_leaks,
        "mast_failure_rate": mast_failure_rate,
        "citation_metrics": cit_metrics,
        "gate_coverage": round(gate_coverage, 4),
        "missing_gates": missing_gates,
        "skill_coverage": round(skill_coverage, 4),
        "missing_skills": missing_skills,
        "check_coverage": round(check_coverage, 4),
        "missing_checks": missing_checks,
        "hard_failures": hard_failures,
    }


def build_inspect_task(
    task_id: str,
    *,
    dataset_path: Path | str | None = None,
) -> Any:
    """Build an Inspect AI ``Task`` for ``task_id`` via lazy import of ``inspect_ai``.

    Raises ``OptionalDependencyMissingError`` with ``uv sync --extra eval`` remediation
    when ``inspect_ai`` is not installed in the current environment.
    """
    spec = get_task_spec(task_id, dataset_path=dataset_path)
    if not is_inspect_ai_available():
        raise OptionalDependencyMissingError("inspect_ai", extra="eval")

    try:
        inspect_mod = importlib.import_module("inspect_ai")
        dataset_mod = importlib.import_module("inspect_ai.dataset")
        scorer_mod = importlib.import_module("inspect_ai.scorer")
    except ImportError as exc:
        raise OptionalDependencyMissingError("inspect_ai", extra="eval") from exc

    task_cls = inspect_mod.Task
    memory_dataset_cls = dataset_mod.MemoryDataset
    sample_cls = dataset_mod.Sample
    score_cls = scorer_mod.Score
    accuracy_fn = scorer_mod.accuracy
    scorer_dec = scorer_mod.scorer

    canonical_id = str(spec["task_id"])

    @scorer_dec(metrics=[accuracy_fn()])
    def _offline_contract_scorer():
        async def _score(state: Any, target: Any) -> Any:
            raw_text = getattr(getattr(state, "output", None), "completion", "") or "{}"
            try:
                submission = json.loads(raw_text)
                if not isinstance(submission, dict):
                    submission = {}
            except json.JSONDecodeError:
                submission = {"schema_valid": False}
            report = score_trajectory_offline(
                canonical_id,
                submission,
                dataset_path=dataset_path,
            )
            return score_cls(
                value=1.0 if report["ok"] else 0.0,
                answer=raw_text,
                explanation=json.dumps(report, ensure_ascii=False),
                metadata=report,
            )

        return _score

    sample = sample_cls(
        id=canonical_id,
        input=spec["prompt"],
        target=json.dumps(
            {
                "required_gates": spec["required_gates"],
                "gold_citations": spec["gold_citations"],
                "expected_checks": spec["expected_checks"],
            },
            ensure_ascii=False,
        ),
        metadata={
            "domain_pack": spec["domain_pack"],
            "locales": spec["locales"],
            "required_skills": spec["required_skills"],
            "benchmark_lineage": spec.get("benchmark_lineage", ""),
        },
    )
    dataset = memory_dataset_cls(samples=[sample], name=f"research-intel-{canonical_id.lower()}")
    return task_cls(
        dataset=dataset,
        scorer=_offline_contract_scorer(),
        name=f"research_intel_{canonical_id.lower().replace('-', '_')}",
        metadata={
            "task_id": canonical_id,
            "adr": "ADR-013",
            "domain_pack": spec["domain_pack"],
        },
    )
