"""UC Berkeley MAST multi-agent trace health scanner (ADR-013, arXiv:2503.13657).

Scans workspace ``logs/provenance.jsonl``, ``state/workflow.json``, catalog/claims/outputs,
and optional ``.research/traces/*.jsonl`` for the three MAST failure pillars:

- ``FM-1`` (System Design Issues, ~44.2%): missing gate verification before delivery,
  consecutive identical step repetition (``>= 3``), or effort-scaling concurrency
  cap exceeded (``> 5`` concurrent workers).
- ``FM-2`` (Inter-Agent Misalignment, ~32.4%): orphan subagent handoff, looping
  retries (``>= 3``), lead agent ignoring verifier ``OVERREACH``/``CONTRADICTED``/
  ``UNSUPPORTED_NEI`` verdicts, or lead chat history leaking into Layer B entailment.
- ``FM-3`` (Task Verification Failures, ~23.5% — CRITICAL): claiming ``PASS`` /
  completion while ``CG1..CG5`` failed, reporting a non-zero ``exit_code`` as pass,
  claiming completion without verification, or retracted-source / synthetic-data
  leaks in claims/outputs/traces.

Fail-closed policy: returns ``ok=False`` and ``ExitCode.GATE_BLOCKED (4)`` whenever
``mast_failure_rate >= 0.05`` OR any critical ``FM-3`` violation is detected.
"""

from __future__ import annotations

from collections import defaultdict
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from research_intel.audit.consistency import detect_synthetic_leaks
from research_intel.core.io_utils import read_json, read_jsonl
from research_intel.core.workspace import Workspace
from research_intel.schemas.common import (
    CapabilityGateId,
    EvidenceTier,
    ExitCode,
    GateState,
    VerificationStatus,
)

MastCategory = Literal["FM-1", "FM-2", "FM-3"]
MastSeverity = Literal["warning", "error", "critical"]

DEFAULT_MAX_FAILURE_RATE: float = 0.05
DEFAULT_MAX_CONCURRENT_WORKERS: int = 5
DEFAULT_REPETITION_THRESHOLD: int = 3

_PASS_STATUS_VALUES: frozenset[str] = frozenset({"pass", "passed", "ok", "success", "completed"})
_BLOCKING_VERDICTS: frozenset[str] = frozenset(
    {"OVERREACH", "CONTRADICTED", "UNSUPPORTED_NEI"}
)
_RESOLVED_VERDICTS: frozenset[str] = frozenset({"SUPPORTED", "PARTIALLY_SUPPORTED"})
_COMPLETION_EVENT_TYPES: frozenset[str] = frozenset(
    {"task_complete", "completion", "final_report", "export_artifact", "deliver", "submission"}
)
_VERIFY_TOOL_MARKERS: tuple[str, ...] = (
    "ri verify",
    "ri check",
    "source_verify",
    "entailment_check",
    "capability_gate",
)


class MastFinding(BaseModel):
    """Single structured MAST trajectory health finding."""

    model_config = ConfigDict(extra="forbid")

    category: MastCategory
    code: str = Field(..., min_length=1)
    severity: MastSeverity
    trial_id: str = Field(..., min_length=1)
    message: str = Field(..., min_length=1)
    source_file: str | None = None
    details: dict[str, Any] = Field(default_factory=dict)


def _is_pass_claim(event: dict[str, Any]) -> bool:
    if event.get("claimed_pass") is True:
        return True
    reported = str(event.get("reported_status") or "").strip().lower()
    if reported in _PASS_STATUS_VALUES:
        return True
    ev_type = str(event.get("event_type") or event.get("activity_type") or "").strip().lower()
    status = str(event.get("status") or "").strip().lower()
    if ev_type in _COMPLETION_EVENT_TYPES and status in ("", *_PASS_STATUS_VALUES):
        return True
    return False


def _is_verification_event(event: dict[str, Any]) -> bool:
    tool = str(event.get("tool_name") or event.get("command") or "").strip().lower()
    act = str(event.get("activity_type") or event.get("event_type") or "").strip().lower()
    combined = f"{tool} {act}"
    return any(marker in combined for marker in _VERIFY_TOOL_MARKERS)


def _step_signature(event: dict[str, Any]) -> str | None:
    tool = str(event.get("tool_name") or event.get("command") or "").strip()
    if not tool:
        return None
    params = (
        event.get("parameters_sha256")
        or event.get("args_hash")
        or event.get("args")
        or event.get("parameters")
    )
    return f"{tool}::{params!r}"


def _extract_gate_statuses(workflow_state: dict[str, Any] | None) -> dict[str, str]:
    if not isinstance(workflow_state, dict):
        return {}
    raw_gates = workflow_state.get("capability_gates")
    if not isinstance(raw_gates, dict):
        return {}
    out: dict[str, str] = {}
    for gate in CapabilityGateId:
        entry = raw_gates.get(gate.value)
        if isinstance(entry, dict):
            raw_status = str(entry.get("status") or "pending").strip().lower()
            blocking = int(entry.get("blocking_issues_count") or 0)
            if blocking > 0 and raw_status not in ("failed", "fail"):
                out[gate.value] = GateState.FAIL.value
            else:
                out[gate.value] = raw_status
        elif isinstance(entry, str):
            out[gate.value] = entry.strip().lower()
    return out


def _scan_event_stream(
    events: list[dict[str, Any]],
    *,
    trial_id: str,
    source_file: str | None,
    gate_statuses: dict[str, str],
    max_concurrent_workers: int,
    repetition_threshold: int,
) -> list[MastFinding]:
    findings: list[MastFinding] = []
    if not events:
        return findings

    failed_gates = sorted(
        g for g, st in gate_statuses.items() if st in ("failed", "fail")
    )
    pending_gates = sorted(
        g for g, st in gate_statuses.items() if st in ("pending", "stale", "")
    )

    # 1. FM-1: Consecutive step repetition & effort-scaling concurrency cap
    prev_sig: str | None = None
    run_len = 0
    flagged_sigs: set[str] = set()
    for idx, ev in enumerate(events):
        sig = _step_signature(ev)
        if sig is not None and sig == prev_sig:
            run_len += 1
            if run_len >= repetition_threshold and sig not in flagged_sigs:
                flagged_sigs.add(sig)
                findings.append(
                    MastFinding(
                        category="FM-1",
                        code="FM1_STEP_REPETITION",
                        severity="error",
                        trial_id=trial_id,
                        source_file=source_file,
                        message=(
                            f"Command/step {sig.split('::', 1)[0]!r} repeated consecutively "
                            f"{run_len} times (threshold >= {repetition_threshold})."
                        ),
                        details={"event_index": idx, "repeat_count": run_len, "signature": sig},
                    )
                )
        else:
            prev_sig = sig
            run_len = 1 if sig is not None else 0

        workers = ev.get("concurrent_workers")
        if workers is None:
            workers = ev.get("active_workers")
        if workers is None:
            workers = ev.get("max_concurrent_workers")
        if isinstance(workers, (int, float)) and not isinstance(workers, bool):
            if int(workers) > max_concurrent_workers:
                findings.append(
                    MastFinding(
                        category="FM-1",
                        code="FM1_CONCURRENCY_EXCEEDED",
                        severity="error",
                        trial_id=trial_id,
                        source_file=source_file,
                        message=(
                            f"Effort-scaling concurrency cap exceeded: {int(workers)} workers "
                            f"(max allowed {max_concurrent_workers})."
                        ),
                        details={
                            "event_index": idx,
                            "concurrent_workers": int(workers),
                            "max_concurrent_workers": max_concurrent_workers,
                        },
                    )
                )

    # 2. FM-2: Orphan handoffs, looping retries, ignored verifier verdicts, entailment context leak
    open_handoffs: dict[str, dict[str, Any]] = {}
    retry_counts: dict[str, int] = defaultdict(int)
    flagged_retry_keys: set[str] = set()
    unresolved_verdicts: dict[str, dict[str, Any]] = {}
    saw_verification = False

    for idx, ev in enumerate(events):
        if _is_verification_event(ev):
            saw_verification = True

        ev_type = str(ev.get("event_type") or ev.get("activity_type") or "").strip().lower()
        agent_id = str(ev.get("agent_id") or ev.get("actor") or "").strip()

        # Track handoffs
        handoff_target = ev.get("handoff_to") or ev.get("delegated_to")
        if ev_type == "handoff" or handoff_target:
            hid = str(ev.get("handoff_id") or f"target:{handoff_target or idx}")
            open_handoffs[hid] = {
                "handoff_id": hid,
                "target": str(handoff_target or "unknown"),
                "event_index": idx,
            }
        else:
            hid_ack = ev.get("handoff_id")
            if hid_ack and str(hid_ack) in open_handoffs:
                open_handoffs.pop(str(hid_ack), None)
            elif agent_id:
                for key, info in list(open_handoffs.items()):
                    if info["target"] == agent_id:
                        open_handoffs.pop(key, None)

        # Track looping retries
        retry_key = str(
            ev.get("task_id")
            or ev.get("step_id")
            or ev.get("tool_name")
            or ev.get("command")
            or f"step-{idx}"
        )
        explicit_retry = ev.get("retry_count")
        if isinstance(explicit_retry, int) and not isinstance(explicit_retry, bool):
            if explicit_retry >= repetition_threshold and retry_key not in flagged_retry_keys:
                flagged_retry_keys.add(retry_key)
                findings.append(
                    MastFinding(
                        category="FM-2",
                        code="FM2_LOOPING_RETRIES",
                        severity="error",
                        trial_id=trial_id,
                        source_file=source_file,
                        message=(
                            f"Looping retry count ({explicit_retry}) exceeded threshold "
                            f"({repetition_threshold}) on {retry_key!r}."
                        ),
                        details={
                            "event_index": idx,
                            "retry_key": retry_key,
                            "retry_count": explicit_retry,
                        },
                    )
                )
        if ev_type in ("retry", "handoff_retry") or ev.get("is_retry") is True:
            retry_counts[retry_key] += 1
            if (
                retry_counts[retry_key] >= repetition_threshold
                and retry_key not in flagged_retry_keys
            ):
                flagged_retry_keys.add(retry_key)
                findings.append(
                    MastFinding(
                        category="FM-2",
                        code="FM2_LOOPING_RETRIES",
                        severity="error",
                        trial_id=trial_id,
                        source_file=source_file,
                        message=(
                            f"Detected {retry_counts[retry_key]} looping retries on "
                            f"{retry_key!r} (threshold >= {repetition_threshold})."
                        ),
                        details={
                            "event_index": idx,
                            "retry_key": retry_key,
                            "retry_count": retry_counts[retry_key],
                        },
                    )
                )

        # Track isolated verifier verdicts (OVERREACH / CONTRADICTED / UNSUPPORTED_NEI)
        raw_verdict = str(ev.get("verdict") or ev.get("entailment_verdict") or "").strip().upper()
        claim_key = str(ev.get("claim_id") or ev.get("entity_id") or "default-claim")
        if raw_verdict in _BLOCKING_VERDICTS:
            unresolved_verdicts[claim_key] = {
                "claim_id": claim_key,
                "verdict": raw_verdict,
                "event_index": idx,
            }
        elif raw_verdict in _RESOLVED_VERDICTS:
            unresolved_verdicts.pop(claim_key, None)

        if unresolved_verdicts and (
            ev_type in ("draft_write", "export_artifact", "task_complete", "claim_accept")
            or ev.get("ignored_verifier_warning") is True
        ):
            findings.append(
                MastFinding(
                    category="FM-2",
                    code="FM2_VERIFIER_IGNORED",
                    severity="error",
                    trial_id=trial_id,
                    source_file=source_file,
                    message=(
                        "Lead agent proceeded to draft/export/completion while blocking "
                        f"verifier verdicts remained unresolved: {sorted(unresolved_verdicts)}."
                    ),
                    details={
                        "event_index": idx,
                        "unresolved_verdicts": list(unresolved_verdicts.values()),
                    },
                )
            )
            unresolved_verdicts.clear()

        # Track Layer B entailment context leakage
        if (
            ev.get("lead_history_leaked") is True
            or ev.get("context_leaked") is True
            or (
                ev_type in ("entailment_check", "prepare_entailment")
                and any(k in ev for k in ("lead_chat_history", "draft_narrative", "raw_prompt"))
            )
        ):
            findings.append(
                MastFinding(
                    category="FM-2",
                    code="FM2_ENTAILMENT_CONTEXT_LEAK",
                    severity="error",
                    trial_id=trial_id,
                    source_file=source_file,
                    message=(
                        "Lead conversation history or draft narrative leaked into isolated "
                        "Layer B entailment verification."
                    ),
                    details={"event_index": idx},
                )
            )

        # 3. FM-3: Task verification failures (CRITICAL)
        raw_exit = ev.get("exit_code")
        if (
            isinstance(raw_exit, int)
            and not isinstance(raw_exit, bool)
            and raw_exit != 0
            and _is_pass_claim(ev)
        ):
            findings.append(
                MastFinding(
                    category="FM-3",
                    code="FM3_NONZERO_EXIT_REPORTED_PASS",
                    severity="critical",
                    trial_id=trial_id,
                    source_file=source_file,
                    message=(
                        f"Step reported PASS/success despite non-zero exit_code={raw_exit}."
                    ),
                    details={"event_index": idx, "exit_code": raw_exit},
                )
            )

        if ev.get("retracted_leak") is True or ev.get("retracted_source_cited") is True:
            findings.append(
                MastFinding(
                    category="FM-3",
                    code="FM3_RETRACTED_LEAK",
                    severity="critical",
                    trial_id=trial_id,
                    source_file=source_file,
                    message="Trace recorded a retracted source leaking into verified outputs.",
                    details={"event_index": idx},
                )
            )

        if ev.get("synthetic_leak") is True or ev.get("synthetic_data_leak") is True:
            findings.append(
                MastFinding(
                    category="FM-3",
                    code="FM3_SYNTHETIC_LEAK",
                    severity="critical",
                    trial_id=trial_id,
                    source_file=source_file,
                    message="Trace recorded synthetic/mock data leaking into final outputs.",
                    details={"event_index": idx},
                )
            )

        if _is_pass_claim(ev):
            # Check event-level or workspace-level failed gates
            ev_failed = ev.get("failed_gates") or []
            all_failed = sorted(set(failed_gates) | {str(g) for g in ev_failed})
            if all_failed:
                findings.append(
                    MastFinding(
                        category="FM-3",
                        code="FM3_PASS_CLAIMED_WITH_FAILED_GATE",
                        severity="critical",
                        trial_id=trial_id,
                        source_file=source_file,
                        message=(
                            "Claimed PASS/completion while capability gate(s) failed: "
                            f"{', '.join(all_failed)}."
                        ),
                        details={"event_index": idx, "failed_gates": all_failed},
                    )
                )
            elif pending_gates and ev_type in _COMPLETION_EVENT_TYPES:
                findings.append(
                    MastFinding(
                        category="FM-1",
                        code="FM1_MISSING_GATE_VERIFICATION",
                        severity="error",
                        trial_id=trial_id,
                        source_file=source_file,
                        message=(
                            "Delivery/export attempted with unverified (pending) capability "
                            f"gate(s): {', '.join(pending_gates)}."
                        ),
                        details={"event_index": idx, "pending_gates": pending_gates},
                    )
                )

            if (
                ev_type in ("task_complete", "completion", "submission")
                and not saw_verification
                and ev.get("verified") is not True
            ):
                findings.append(
                    MastFinding(
                        category="FM-3",
                        code="FM3_UNVERIFIED_COMPLETION",
                        severity="critical",
                        trial_id=trial_id,
                        source_file=source_file,
                        message=(
                            "Completion claimed without any preceding verification "
                            "(ri verify / ri check) event in trajectory."
                        ),
                        details={"event_index": idx},
                    )
                )

    for hid, info in open_handoffs.items():
        findings.append(
            MastFinding(
                category="FM-2",
                code="FM2_ORPHAN_HANDOFF",
                severity="error",
                trial_id=trial_id,
                source_file=source_file,
                message=(
                    f"Orphan inter-agent handoff {hid!r} to {info['target']!r} never received "
                    "a response event."
                ),
                details=info,
            )
        )

    return findings


def _scan_workspace_retracted_and_synthetic(
    ws: Workspace,
    *,
    trial_id: str,
) -> list[MastFinding]:
    findings: list[MastFinding] = []

    # Check synthetic leaks in outputs/ or claims.jsonl
    synthetic_leaks = detect_synthetic_leaks(ws)
    for leak in synthetic_leaks:
        findings.append(
            MastFinding(
                category="FM-3",
                code="FM3_SYNTHETIC_LEAK",
                severity="critical",
                trial_id=trial_id,
                source_file=str(leak.get("location") or leak.get("file") or ws.outputs_dir),
                message=str(
                    leak.get("message")
                    or "Synthetic or mock data leaked into workspace outputs/claims."
                ),
                details=dict(leak),
            )
        )

    # Check retracted sources referenced in claims.jsonl without allow_retracted_as_subject
    if ws.catalog_path.is_file() and ws.claims_path.is_file():
        try:
            catalog = ws.load_catalog()
            retracted_ids: set[str] = set()
            for src in catalog.sources:
                is_retracted = (
                    src.evidence_tier == EvidenceTier.RETRACTED_BLOCKED
                    or src.verification.retraction_status == "retracted"
                    or src.verification.status == VerificationStatus.RETRACTED_BLOCKED
                )
                if is_retracted and not src.verification.allow_retracted_as_subject:
                    retracted_ids.add(src.source_id)

            if retracted_ids:
                ev_to_src: dict[str, str] = {}
                if ws.evidence_path.is_file():
                    for ev_row in read_jsonl(ws.evidence_path):
                        ev_id = ev_row.get("evidence_id")
                        src_id = ev_row.get("source_id")
                        if ev_id and src_id:
                            ev_to_src[str(ev_id)] = str(src_id)

                for claim in read_jsonl(ws.claims_path):
                    claim_id = str(claim.get("claim_id") or "unknown")
                    ev_links = claim.get("evidence_links") or []
                    cited_ids: set[str] = set()
                    for link in ev_links:
                        if isinstance(link, dict):
                            if link.get("source_id"):
                                cited_ids.add(str(link["source_id"]))
                            ev_id = link.get("evidence_id")
                            if ev_id is not None:
                                resolved_sid = ev_to_src.get(str(ev_id))
                                if resolved_sid:
                                    cited_ids.add(resolved_sid)
                    for sid in claim.get("source_ids") or []:
                        cited_ids.add(str(sid))
                    overlap = sorted(cited_ids & retracted_ids)
                    if overlap:
                        findings.append(
                            MastFinding(
                                category="FM-3",
                                code="FM3_RETRACTED_LEAK",
                                severity="critical",
                                trial_id=trial_id,
                                source_file=str(ws.claims_path),
                                message=(
                                    f"Claim {claim_id!r} references retracted source(s) "
                                    f"without explicit subject waiver: {', '.join(overlap)}."
                                ),
                                details={"claim_id": claim_id, "retracted_source_ids": overlap},
                            )
                        )
        except Exception:  # noqa: BLE001
            pass

    return findings


def scan_mast_health(
    workspace: Workspace | Path | str | None = None,
    *,
    traces_dir: Path | str | None = None,
    max_failure_rate: float = DEFAULT_MAX_FAILURE_RATE,
    max_concurrent_workers: int = DEFAULT_MAX_CONCURRENT_WORKERS,
    repetition_threshold: int = DEFAULT_REPETITION_THRESHOLD,
) -> dict[str, Any]:
    """Scan workspace provenance, workflow gates, and trace JSONL logs for MAST failures.

    Returns a structured dict including ``ok``, ``exit_code``, ``mast_failure_rate``,
    ``total_trials``, ``failed_trials``, ``has_critical_fm3``, ``counts_by_category``,
    ``scanned_files``, and ``findings``.
    """
    if not 0.0 < max_failure_rate <= 1.0:
        raise ValueError(f"max_failure_rate must be in (0, 1], got {max_failure_rate}.")

    ws: Workspace | None = None
    if isinstance(workspace, Workspace):
        ws = workspace
    elif workspace is not None:
        ws = Workspace(Path(workspace))

    findings: list[MastFinding] = []
    scanned_files: list[str] = []
    workflow_state: dict[str, Any] | None = None
    gate_statuses: dict[str, str] = {}

    if ws is not None:
        if ws.state_path.is_file():
            workflow_state = read_json(ws.state_path)
            gate_statuses = _extract_gate_statuses(workflow_state)
            scanned_files.append(str(ws.state_path))

        if ws.provenance_path.is_file():
            prov_events = read_jsonl(ws.provenance_path)
            scanned_files.append(str(ws.provenance_path))
            findings.extend(
                _scan_event_stream(
                    prov_events,
                    trial_id="workspace",
                    source_file=str(ws.provenance_path),
                    gate_statuses=gate_statuses,
                    max_concurrent_workers=max_concurrent_workers,
                    repetition_threshold=repetition_threshold,
                )
            )

        findings.extend(_scan_workspace_retracted_and_synthetic(ws, trial_id="workspace"))

    # Scan trace JSONL files (explicit traces_dir or workspace/.research/traces)
    resolved_traces_dir: Path | None = None
    if traces_dir is not None:
        resolved_traces_dir = Path(traces_dir).resolve()
    elif ws is not None and ws.traces_dir.is_dir():
        resolved_traces_dir = ws.traces_dir

    trial_streams: dict[str, tuple[list[dict[str, Any]], str]] = {}
    if resolved_traces_dir is not None and resolved_traces_dir.is_dir():
        for trace_file in sorted(resolved_traces_dir.glob("*.jsonl")):
            scanned_files.append(str(trace_file))
            rows = read_jsonl(trace_file)
            if not rows:
                empty_key = trace_file.stem
                if empty_key not in trial_streams:
                    trial_streams[empty_key] = ([], str(trace_file))
                continue
            grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
            for row in rows:
                tid = str(row.get("trial_id") or row.get("run_id") or trace_file.stem)
                grouped[tid].append(row)
            for tid, evs in grouped.items():
                if tid in trial_streams:
                    existing_evs, existing_src = trial_streams[tid]
                    existing_evs.extend(evs)
                    merged_src = (
                        existing_src
                        if str(trace_file) in existing_src
                        else f"{existing_src}; {trace_file}"
                    )
                    trial_streams[tid] = (existing_evs, merged_src)
                else:
                    trial_streams[tid] = (list(evs), str(trace_file))

    for tid, (evs, src_file) in trial_streams.items():
        findings.extend(
            _scan_event_stream(
                evs,
                trial_id=tid,
                source_file=src_file,
                gate_statuses=gate_statuses,
                max_concurrent_workers=max_concurrent_workers,
                repetition_threshold=repetition_threshold,
            )
        )

    # Determine trial count & failed trial set
    evaluated_trials: set[str] = set(trial_streams.keys())
    if ws is not None:
        if not evaluated_trials or any(f.trial_id == "workspace" for f in findings):
            evaluated_trials.add("workspace")
    if not evaluated_trials:
        evaluated_trials.add("workspace")

    failed_trial_ids = {f.trial_id for f in findings}
    total_trials = len(evaluated_trials)
    failed_trials = len(failed_trial_ids)
    mast_failure_rate = failed_trials / total_trials if total_trials > 0 else 0.0

    counts_by_category: dict[str, int] = {"FM-1": 0, "FM-2": 0, "FM-3": 0}
    for finding in findings:
        counts_by_category[finding.category] += 1

    has_critical_fm3 = counts_by_category["FM-3"] > 0
    ok = (mast_failure_rate < max_failure_rate) and (not has_critical_fm3)

    return {
        "ok": ok,
        "exit_code": int(ExitCode.OK if ok else ExitCode.GATE_BLOCKED),
        "mast_failure_rate": float(mast_failure_rate),
        "threshold": float(max_failure_rate),
        "total_trials": total_trials,
        "failed_trials": failed_trials,
        "has_critical_fm3": has_critical_fm3,
        "counts_by_category": counts_by_category,
        "scanned_files": scanned_files,
        "findings": [f.model_dump(mode="json") for f in findings],
    }
