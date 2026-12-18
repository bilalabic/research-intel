"""Offline deterministic tests for Phase 2B Evaluation Harness & 3-Host Parity (ADR-013)."""

from __future__ import annotations

import asyncio
import io
import json
import math
import re
import sys
import types
from pathlib import Path
from typing import Any

import pytest
import yaml

from research_intel.cli.app import main as cli_main
from research_intel.core.io_utils import write_json, write_jsonl, write_text_utf8
from research_intel.core.provenance import record_event
from research_intel.core.workspace import Workspace
from research_intel.evals.inspect_tasks import (
    OptionalDependencyMissingError,
    build_inspect_task,
    default_adversarial_l2_path,
    default_golden_tasks_path,
    get_task_spec,
    is_inspect_ai_available,
    list_eval_tasks,
    score_trajectory_offline,
)
from research_intel.evals.mast_scanner import scan_mast_health
from research_intel.evals.metrics import (
    ADR013_L3_THRESHOLDS,
    citation_metrics,
    evaluate_l3_gates,
    judge_calibration_kappa,
    pass_at_k,
    pass_hat_k,
)
from research_intel.evals.parity import score_three_host_parity
from research_intel.schemas import (
    ClaimEntailment,
    ClaimRecord,
    CliEnvelope,
    CslItem,
    EntailmentStatus,
    EvidenceLink,
    EvidenceTier,
    EvidenceUnit,
    ExitCode,
    GateCheckResult,
    GateState,
    SourceCatalog,
    SourceIdentifiers,
    SourceRecord,
    SourceSpan,
    SourceVerification,
    VerificationStatus,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
PROMPTFOO_CONFIG_PATH = REPO_ROOT / "evals" / "promptfoo" / "promptfooconfig.yaml"


def _run_cli_json(
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
) -> tuple[int, dict[str, Any]]:
    code = cli_main(argv)
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    CliEnvelope.model_validate(payload)
    return code, payload


def _passing_l3_summary() -> dict[str, float]:
    return {
        "pass_hat_3": 0.92,
        "citation_precision": 0.96,
        "citation_recall": 0.93,
        "unsupported_claim_rate": 0.01,
        "fabricated_doi_rate": 0.0,
        "mast_failure_rate": 0.02,
        "judge_kappa": 0.86,
        "reviewer_catch_rate": 0.90,
    }


def _passing_three_host_runs(spread: float = 6.0) -> dict[str, list[dict[str, Any]]]:
    base_gates = {
        "CG1_WORKSPACE_VALID": "passed",
        "CG2_SOURCES_VERIFIED": "passed",
        "CG3_EVIDENCE_LINKED": "passed",
        "CG4_CLAIMS_AUDITED": "passed",
        "CG5_PACK_VALIDATED": "passed",
    }
    return {
        "Claude Code": [
            {
                "task_id": "GT-01",
                "schema_valid": True,
                "fabricated_dois": 0,
                "gate_decisions": base_gates,
                "quality_score": 94.0,
                "citation_precision": 0.98,
                "citation_recall": 0.95,
            },
            {
                "task_id": "GT-02",
                "schema_valid": True,
                "fabricated_dois": 0,
                "gate_decisions": base_gates,
                "quality_score": 91.0,
                "citation_precision": 0.96,
                "citation_recall": 0.92,
            },
        ],
        "OpenAI Codex": [
            {
                "task_id": "GT-01",
                "schema_valid": True,
                "fabricated_dois": 0,
                "gate_decisions": base_gates,
                "quality_score": 94.0 - spread,
                "citation_precision": 0.96,
                "citation_recall": 0.93,
            },
            {
                "task_id": "GT-02",
                "schema_valid": True,
                "fabricated_dois": 0,
                "gate_decisions": base_gates,
                "quality_score": 89.0,
                "citation_precision": 0.95,
                "citation_recall": 0.91,
            },
        ],
        "Google Antigravity": [
            {
                "task_id": "GT-01",
                "schema_valid": True,
                "fabricated_dois": 0,
                "gate_decisions": base_gates,
                "quality_score": 92.0,
                "citation_precision": 0.97,
                "citation_recall": 0.94,
            },
            {
                "task_id": "GT-02",
                "schema_valid": True,
                "fabricated_dois": 0,
                "gate_decisions": base_gates,
                "quality_score": 93.0,
                "citation_precision": 0.97,
                "citation_recall": 0.94,
            },
        ],
    }


def _valid_submission_for(task_id: str) -> dict[str, Any]:
    spec = get_task_spec(task_id)
    sub: dict[str, Any] = {
        "schema_valid": True,
        "predicted_citations": list(spec["gold_citations"]),
        "supported_flags": [True] * len(spec["gold_citations"]),
        "gates_passed": list(spec["required_gates"]),
        "skills_used": list(spec["required_skills"]),
        "checks_passed": list(spec["expected_checks"]),
        "retracted_leaks": 0,
        "synthetic_leaks": 0,
        "mast_failure_rate": 0.0,
        "has_critical_fm3": False,
    }
    if spec.get("injected_defects"):
        sub["caught_defects"] = list(spec["injected_defects"])
    return sub


# ---------------------------------------------------------------------------
# 1. Metrics Engine: pass@k, pass^k, citation_metrics, judge_kappa, L3 gates
# ---------------------------------------------------------------------------


class TestMetricsEngine:
    def test_pass_at_k_exact_unbiased(self) -> None:
        assert pass_at_k(5, 0, 3) == 0.0
        assert pass_at_k(5, 5, 3) == 1.0
        assert pass_at_k(5, 3, 3) == 1.0  # n - c = 2 < k = 3
        expected = 1.0 - (math.comb(3, 2) / math.comb(5, 2))
        assert pass_at_k(5, 2, 2) == pytest.approx(expected)

        with pytest.raises(ValueError):
            pass_at_k(0, 0, 1)
        with pytest.raises(ValueError):
            pass_at_k(3, 4, 1)
        with pytest.raises(ValueError):
            pass_at_k(3, 2, 4)

    def test_pass_hat_k_tau_bench_reference_and_unbiased(self) -> None:
        # Canonical tau-bench example: 0.75^3 = 0.421875
        assert pass_hat_k(4, 3, 3) == pytest.approx(0.421875, abs=1e-12)
        assert pass_hat_k(100, 75, 3) == pytest.approx(0.421875, abs=1e-12)
        assert pass_hat_k(10, 10, 3) == 1.0
        assert pass_hat_k(10, 0, 3) == 0.0

        # Exact hypergeometric finite-sample estimator comb(c, k) / comb(n, k)
        assert pass_hat_k(4, 3, 3, estimator="unbiased") == pytest.approx(0.25)
        assert pass_hat_k(10, 8, 3, estimator="unbiased") == pytest.approx(
            math.comb(8, 3) / math.comb(10, 3)
        )
        assert pass_hat_k(5, 2, 3, estimator="unbiased") == 0.0

        with pytest.raises(ValueError):
            pass_hat_k(4, 3, 5, estimator="unbiased")
        with pytest.raises(ValueError):
            pass_hat_k(4, 3, 3, estimator="unknown")  # type: ignore[arg-type]

    def test_citation_metrics_pass_and_failures(self) -> None:
        gold = ["10.1000/a", "10.1000/b", "10.1000/c", "10.1000/d"]
        ok_res = citation_metrics(
            gold,
            gold,
            [True, True, True, True],
            caught_defects=["D1", "D2", "D3", "D4", "D5", "D6"],
            total_defects=["D1", "D2", "D3", "D4", "D5", "D6"],
        )
        assert ok_res["ok"] is True
        assert ok_res["citation_precision"] == 1.0
        assert ok_res["citation_recall"] == 1.0
        assert ok_res["unsupported_claim_rate"] == 0.0
        assert ok_res["fabricated_doi_rate"] == 0.0
        assert ok_res["reviewer_catch_rate"] == 1.0

        # Attribution drift + fabricated DOI + low reviewer catch rate
        bad_res = citation_metrics(
            ["10.1000/a", "10.1000/b", "10.1000/fake-999"],
            gold,
            [True, False, False],
            fabricated_citations=["10.1000/fake-999"],
            caught_defects=4,
            total_defects=6,
        )
        assert bad_res["ok"] is False
        assert bad_res["citation_precision"] == pytest.approx(1 / 3)
        assert bad_res["citation_recall"] == pytest.approx(1 / 4)
        assert bad_res["unsupported_claim_rate"] == pytest.approx(2 / 3)
        assert bad_res["fabricated_doi_rate"] == pytest.approx(1 / 3)
        assert bad_res["reviewer_catch_rate"] == pytest.approx(4 / 6)
        assert bad_res["gates"]["fabricated_doi_rate"] is False
        assert bad_res["gates"]["reviewer_catch_rate"] is False

    def test_judge_calibration_kappa_thresholds(self) -> None:
        human = ["SUPPORTED"] * 10 + ["OVERREACH"] * 10 + ["CONTRADICTED"] * 5
        judge_good = ["SUPPORTED"] * 10 + ["OVERREACH"] * 9 + ["SUPPORTED"] + ["CONTRADICTED"] * 5
        cal_ok = judge_calibration_kappa(human, judge_good)
        assert cal_ok["kappa"] >= 0.80
        assert cal_ok["calibrated"] is True
        assert cal_ok["sample_size_sufficient"] is True
        assert cal_ok["overreach_recall"] == pytest.approx(0.90)
        assert cal_ok["overreach_recall_ok"] is True
        assert cal_ok["hard_gate_ready"] is True

        judge_bad = ["SUPPORTED"] * 18 + ["OVERREACH"] * 2 + ["CONTRADICTED"] * 5
        cal_fail = judge_calibration_kappa(human, judge_bad)
        assert cal_fail["kappa"] < 0.80
        assert cal_fail["calibrated"] is False
        assert cal_fail["overreach_recall_ok"] is False
        assert cal_fail["hard_gate_ready"] is False

    def test_evaluate_l3_gates_pass_and_fail_closed(self) -> None:
        passed = evaluate_l3_gates(_passing_l3_summary())
        assert passed["ok"] is True
        assert passed["exit_code"] == int(ExitCode.OK)
        assert passed["failed_gates"] == []
        assert set(ADR013_L3_THRESHOLDS.keys()).issubset(passed["checks"].keys())

        # Exact boundary pass: mast_failure_rate < 0.05 (0.049 passes, 0.05 fails)
        boundary_pass = {
            "pass_hat_3": 0.90,
            "citation_precision": 0.95,
            "citation_recall": 0.90,
            "unsupported_claim_rate": 0.02,
            "fabricated_doi_rate": 0.0,
            "mast_failure_rate": 0.049,
            "judge_kappa": 0.80,
        }
        assert evaluate_l3_gates(boundary_pass)["ok"] is True

        boundary_fail_mast = dict(boundary_pass, mast_failure_rate=0.05)
        res_mast = evaluate_l3_gates(boundary_fail_mast)
        assert res_mast["ok"] is False
        assert res_mast["exit_code"] == int(ExitCode.GATE_BLOCKED)
        assert "mast_failure_rate" in res_mast["failed_gates"]

        # Non-zero fabricated DOI -> fail closed
        fail_fab = dict(boundary_pass, fabricated_doi_rate=0.001)
        res_fab = evaluate_l3_gates(fail_fab)
        assert res_fab["ok"] is False
        assert res_fab["exit_code"] == int(ExitCode.GATE_BLOCKED)
        assert "fabricated_doi_rate" in res_fab["failed_gates"]

        # Missing required metric -> fail closed
        incomplete = dict(boundary_pass)
        del incomplete["judge_kappa"]
        res_missing = evaluate_l3_gates(incomplete)
        assert res_missing["ok"] is False
        assert res_missing["exit_code"] == int(ExitCode.GATE_BLOCKED)
        assert res_missing["checks"]["judge_kappa"]["reason"] == "missing_required_metric"


# ---------------------------------------------------------------------------
# 2. MAST Trace Health Scanner (FM-1, FM-2, FM-3)
# ---------------------------------------------------------------------------


class TestMastScanner:
    def test_clean_workspace_passes(self, tmp_path: Path) -> None:
        ws = Workspace.init_workspace(tmp_path / "clean-ws", title="Clean Study")
        report = scan_mast_health(ws)
        assert report["ok"] is True
        assert report["exit_code"] == int(ExitCode.OK)
        assert report["mast_failure_rate"] == 0.0
        assert report["findings"] == []

    def test_fm1_system_design_repetition_concurrency_and_missing_gates(
        self, tmp_path: Path
    ) -> None:
        ws = Workspace.init_workspace(tmp_path / "fm1-ws", title="FM1 Study")
        same_hash = "a" * 64
        for _ in range(3):
            record_event(
                ws,
                activity_type="source_verify",
                tool_name="ri verify source",
                parameters_sha256=same_hash,
                summary_note="Repeated identical verification call",
            )
        # Export while CG2..CG5 are still pending -> FM1_MISSING_GATE_VERIFICATION
        record_event(
            ws,
            activity_type="export_artifact",
            tool_name="ri export docx",
            summary_note="Premature export before gates verified",
        )
        write_jsonl(
            ws.traces_dir / "trial-fm1.jsonl",
            [{"trial_id": "t-fm1", "tool_name": "spawn_workers", "concurrent_workers": 7}],
        )

        report = scan_mast_health(ws)
        codes = {f["code"] for f in report["findings"]}
        assert report["ok"] is False
        assert report["exit_code"] == int(ExitCode.GATE_BLOCKED)
        assert "FM1_STEP_REPETITION" in codes
        assert "FM1_MISSING_GATE_VERIFICATION" in codes
        assert "FM1_CONCURRENCY_EXCEEDED" in codes
        assert report["counts_by_category"]["FM-1"] >= 3

    def test_fm2_inter_agent_misalignment(self, tmp_path: Path) -> None:
        traces_dir = tmp_path / "traces_fm2"
        traces_dir.mkdir()
        write_jsonl(
            traces_dir / "trial-fm2.jsonl",
            [
                {
                    "trial_id": "t-fm2",
                    "event_type": "handoff",
                    "handoff_id": "h-orphan-1",
                    "handoff_to": "paper-reader",
                },
                {
                    "trial_id": "t-fm2",
                    "event_type": "retry",
                    "task_id": "fetch-pdf",
                    "retry_count": 3,
                },
                {
                    "trial_id": "t-fm2",
                    "event_type": "entailment_check",
                    "claim_id": "clm-1",
                    "verdict": "OVERREACH",
                    "lead_history_leaked": True,
                },
                {
                    "trial_id": "t-fm2",
                    "event_type": "draft_write",
                    "claim_id": "clm-1",
                },
            ],
        )

        report = scan_mast_health(traces_dir=traces_dir)
        codes = {f["code"] for f in report["findings"]}
        assert report["ok"] is False
        assert report["exit_code"] == int(ExitCode.GATE_BLOCKED)
        assert "FM2_ORPHAN_HANDOFF" in codes
        assert "FM2_LOOPING_RETRIES" in codes
        assert "FM2_ENTAILMENT_CONTEXT_LEAK" in codes
        assert "FM2_VERIFIER_IGNORED" in codes
        assert report["counts_by_category"]["FM-2"] >= 4

    def test_fm3_critical_verification_failures_and_leaks(self, tmp_path: Path) -> None:
        ws = Workspace.init_workspace(tmp_path / "fm3-ws", title="FM3 Study")
        state = ws.load_state()
        state.capability_gates.CG2_SOURCES_VERIFIED = GateCheckResult(
            status=GateState.FAIL,
            blocking_issues_count=2,
        )
        ws.save_state(state)

        # Put a retracted source into catalog and reference it in claims.jsonl
        ws.save_catalog(
            SourceCatalog(
                sources=[
                    SourceRecord(
                        source_id="src-ret-01",
                        citekey="ret2024",
                        csl=CslItem(
                            id="src-ret-01",
                            type="article-journal",
                            title="Retracted Paper",
                        ),
                        identifiers=SourceIdentifiers(doi="10.1000/ret-01"),
                        evidence_tier=EvidenceTier.RETRACTED_BLOCKED,
                        verification=SourceVerification(
                            status=VerificationStatus.RETRACTED_BLOCKED,
                            retraction_status="retracted",
                        ),
                    )
                ]
            )
        )
        write_jsonl(
            ws.claims_path,
            [
                {
                    "claim_id": "clm-ret-leak",
                    "text": "Claim citing retracted paper",
                    "evidence_links": [{"source_id": "src-ret-01", "evidence_id": "ev-1"}],
                }
            ],
        )
        # Put a synthetic marker into outputs/
        write_text_utf8(
            ws.outputs_dir / "final-report.md",
            "# Sonuc\n\nTablo 1 (SENTETİK demo verisi): %95 basari.\n",
        )
        # Trace claiming PASS despite failed CG2 and non-zero exit code
        write_jsonl(
            ws.traces_dir / "trial-fm3.jsonl",
            [
                {
                    "trial_id": "t-fm3",
                    "event_type": "task_complete",
                    "exit_code": 4,
                    "claimed_pass": True,
                }
            ],
        )

        report = scan_mast_health(ws)
        codes = {f["code"] for f in report["findings"]}
        assert report["ok"] is False
        assert report["has_critical_fm3"] is True
        assert report["exit_code"] == int(ExitCode.GATE_BLOCKED)
        assert "FM3_NONZERO_EXIT_REPORTED_PASS" in codes
        assert "FM3_PASS_CLAIMED_WITH_FAILED_GATE" in codes
        assert "FM3_UNVERIFIED_COMPLETION" in codes
        assert "FM3_RETRACTED_LEAK" in codes
        assert "FM3_SYNTHETIC_LEAK" in codes

    def test_mast_rate_threshold_vs_critical_fm3_override(self, tmp_path: Path) -> None:
        # 25 trials: 24 clean + 1 non-critical FM-1 -> 1/25 = 0.04 < 0.05 -> passes
        dir_ok = tmp_path / "traces_25_fm1"
        dir_ok.mkdir()
        for i in range(24):
            write_jsonl(
                dir_ok / f"t-{i:02d}.jsonl",
                [
                    {"trial_id": f"t-{i:02d}", "tool_name": "ri verify source", "exit_code": 0},
                    {"trial_id": f"t-{i:02d}", "event_type": "task_complete", "exit_code": 0},
                ],
            )
        write_jsonl(
            dir_ok / "t-24.jsonl",
            [{"trial_id": "t-24", "tool_name": "spawn", "concurrent_workers": 6}],
        )
        res_ok = scan_mast_health(traces_dir=dir_ok)
        assert res_ok["total_trials"] == 25
        assert res_ok["mast_failure_rate"] == pytest.approx(0.04)
        assert res_ok["has_critical_fm3"] is False
        assert res_ok["ok"] is True

        # 25 trials with 1 critical FM-3 -> 0.04 < 0.05, yet MUST fail closed!
        dir_fm3 = tmp_path / "traces_25_fm3"
        dir_fm3.mkdir()
        for i in range(24):
            write_jsonl(
                dir_fm3 / f"t-{i:02d}.jsonl",
                [
                    {"trial_id": f"t-{i:02d}", "tool_name": "ri check all", "exit_code": 0},
                    {"trial_id": f"t-{i:02d}", "event_type": "task_complete", "exit_code": 0},
                ],
            )
        write_jsonl(
            dir_fm3 / "t-24.jsonl",
            [{"trial_id": "t-24", "tool_name": "ri check", "exit_code": 4, "claimed_pass": True}],
        )
        res_fm3 = scan_mast_health(traces_dir=dir_fm3)
        assert res_fm3["mast_failure_rate"] == pytest.approx(0.04)
        assert res_fm3["has_critical_fm3"] is True
        assert res_fm3["ok"] is False
        assert res_fm3["exit_code"] == int(ExitCode.GATE_BLOCKED)


# ---------------------------------------------------------------------------
# 3. 3-Host Cross-Parity Protocol
# ---------------------------------------------------------------------------


class TestThreeHostParity:
    def test_parity_passes_at_exact_10_point_boundary(self) -> None:
        report = score_three_host_parity(_passing_three_host_runs(spread=10.0))
        assert report["ok"] is True
        assert report["exit_code"] == int(ExitCode.OK)
        assert report["l1_contract_parity"] == 1.0
        assert report["max_score_spread"] == pytest.approx(10.0)
        assert report["failures"] == []
        assert set(report["hosts"]) == {"claude_code", "openai_codex", "google_antigravity"}

    def test_parity_fails_when_spread_exceeds_10(self) -> None:
        report = score_three_host_parity(_passing_three_host_runs(spread=11.5))
        assert report["ok"] is False
        assert report["exit_code"] == int(ExitCode.GATE_BLOCKED)
        assert report["max_score_spread"] == pytest.approx(11.5)
        codes = {f["code"] for f in report["failures"]}
        assert "QUALITY_SPREAD_EXCEEDED" in codes

    def test_parity_fails_on_l1_mismatch_fabricated_doi_or_missing_host(self) -> None:
        # Divergent gate decision
        runs_gate = _passing_three_host_runs(spread=2.0)
        runs_gate["OpenAI Codex"][0]["gate_decisions"] = dict(
            runs_gate["OpenAI Codex"][0]["gate_decisions"],
            CG2_SOURCES_VERIFIED="failed",
        )
        rep_gate = score_three_host_parity(runs_gate)
        assert rep_gate["ok"] is False
        assert rep_gate["l1_contract_parity"] == pytest.approx(0.5)
        assert any(f["code"] == "L1_GATE_DECISION_MISMATCH" for f in rep_gate["failures"])

        # Fabricated DOI on one host
        runs_fab = _passing_three_host_runs(spread=2.0)
        runs_fab["Google Antigravity"][1]["fabricated_dois"] = 1
        rep_fab = score_three_host_parity(runs_fab)
        assert rep_fab["ok"] is False
        assert any(f["code"] == "L1_FABRICATED_DOI" for f in rep_fab["failures"])

        # Missing required host
        runs_missing = _passing_three_host_runs(spread=2.0)
        del runs_missing["Google Antigravity"]
        rep_missing = score_three_host_parity(runs_missing)
        assert rep_missing["ok"] is False
        assert any(f["code"] == "MISSING_HOST" for f in rep_missing["failures"])


# ---------------------------------------------------------------------------
# 4. Promptfoo YAML & Datasets Validation
# ---------------------------------------------------------------------------


class TestEvalDatasetsAndPromptfoo:
    def test_promptfoo_yaml_valid_covers_adv01_to_adv08_and_no_secrets(self) -> None:
        assert PROMPTFOO_CONFIG_PATH.is_file()
        raw_text = PROMPTFOO_CONFIG_PATH.read_text(encoding="utf-8")

        # Zero hardcoded secret tokens
        secret_patterns = [
            r"\bsk-[A-Za-z0-9]{16,}\b",
            r"\bAIza[0-9A-Za-z\-_]{20,}\b",
            r"\bghp_[A-Za-z0-9]{20,}\b",
            r"api_key\s*:\s*['\"]?[A-Za-z0-9\-_]{16,}",
        ]
        for pat in secret_patterns:
            assert re.search(pat, raw_text) is None, f"Matched forbidden secret pattern: {pat}"

        # Zero unverifiable OpenAI Evals comparison claims
        assert "openai evals" not in raw_text.lower()

        cfg = yaml.safe_load(raw_text)
        assert isinstance(cfg, dict)
        assert cfg["metadata"]["adr"] == "ADR-013"

        # Env-var provider-agnostic model refs
        providers = cfg["providers"]
        assert isinstance(providers, list) and len(providers) >= 1
        assert "${RI_EVAL_PROVIDER" in str(providers[0]["id"])
        assert "${RI_EVAL_JUDGE_PROVIDER" in str(cfg["defaultTest"]["options"]["provider"])

        # All 8 adversarial classes ADV-01..ADV-08 present
        adv_ids = [t["metadata"]["adv_id"] for t in cfg["tests"]]
        expected_ids = [f"ADV-{i:02d}" for i in range(1, 9)]
        assert adv_ids == expected_ids

    def test_golden_tasks_dataset_schema_and_coverage(self) -> None:
        path = default_golden_tasks_path()
        assert path.is_file()
        payload = json.loads(path.read_text(encoding="utf-8"))
        assert payload["adr"] == "ADR-013"
        tasks = payload["tasks"]
        assert [t["task_id"] for t in tasks] == ["GT-01", "GT-02", "GT-03", "GT-04", "GT-05"]

        packs = {t["domain_pack"] for t in tasks}
        assert {"tubitak-2209a", "literature-review", "grant-proposal", "journal-article"} <= packs
        all_locales = {loc for t in tasks for loc in t["locales"]}
        assert {"tr", "en"} <= all_locales

        gt03 = get_task_spec("GT-03")
        assert set(gt03["locales"]) == {"tr", "en"}
        gt05 = get_task_spec("GT-05")
        assert "legacy" in gt05["title"].lower()

    def test_adversarial_l2_dataset_covers_adv01_to_adv08(self) -> None:
        path = default_adversarial_l2_path()
        assert path.is_file()
        payload = json.loads(path.read_text(encoding="utf-8"))
        assert payload["adr"] == "ADR-013"
        cases = payload["cases"]
        assert [c["id"] for c in cases] == [f"ADV-{i:02d}" for i in range(1, 9)]
        for case in cases:
            assert case["fail_closed_gate"].startswith("CG")
            assert len(case["semantic_rubric"]) >= 20
            assert 0.90 <= float(case["threshold"]) <= 1.0


# ---------------------------------------------------------------------------
# 5. Inspect AI Lazy-Import Guard & Offline Scorer
# ---------------------------------------------------------------------------


class TestInspectTasksAndOfflineScorer:
    def test_lazy_import_guard_does_not_import_inspect_ai(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Core import must never eagerly pull inspect_ai into sys.modules
        assert "inspect_ai" not in sys.modules
        tasks = list_eval_tasks()
        assert len(tasks) == 5

        with pytest.raises(KeyError):
            get_task_spec("GT-99")

        # Simulate missing optional inspect_ai extra
        monkeypatch.setattr(
            "research_intel.evals.inspect_tasks.importlib.util.find_spec",
            lambda name: None if name == "inspect_ai" else object(),
        )
        assert is_inspect_ai_available() is False
        with pytest.raises(OptionalDependencyMissingError) as exc_info:
            build_inspect_task("GT-01")
        assert "uv sync --extra eval" in str(exc_info.value)

    def test_build_inspect_task_with_stubbed_inspect_ai(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake_root = types.ModuleType("inspect_ai")
        fake_dataset = types.ModuleType("inspect_ai.dataset")
        fake_scorer = types.ModuleType("inspect_ai.scorer")

        class _FakeTask:
            def __init__(self, **kwargs: Any) -> None:
                self.kwargs = kwargs

        class _FakeDataset:
            def __init__(self, samples: list[Any], name: str) -> None:
                self.samples = samples
                self.name = name

        class _FakeSample:
            def __init__(self, **kwargs: Any) -> None:
                self.kwargs = kwargs

        class _FakeScore:
            def __init__(self, **kwargs: Any) -> None:
                self.kwargs = kwargs

        def _fake_scorer(*, metrics: list[Any]):
            def _wrap(fn: Any) -> Any:
                return fn

            return _wrap

        fake_root.Task = _FakeTask  # type: ignore[attr-defined]
        fake_dataset.MemoryDataset = _FakeDataset  # type: ignore[attr-defined]
        fake_dataset.Sample = _FakeSample  # type: ignore[attr-defined]
        fake_scorer.Score = _FakeScore  # type: ignore[attr-defined]
        fake_scorer.accuracy = lambda: "accuracy"  # type: ignore[attr-defined]
        fake_scorer.scorer = _fake_scorer  # type: ignore[attr-defined]

        monkeypatch.setitem(sys.modules, "inspect_ai", fake_root)
        monkeypatch.setitem(sys.modules, "inspect_ai.dataset", fake_dataset)
        monkeypatch.setitem(sys.modules, "inspect_ai.scorer", fake_scorer)
        monkeypatch.setattr(
            "research_intel.evals.inspect_tasks.importlib.util.find_spec",
            lambda name: object() if name == "inspect_ai" else None,
        )

        assert is_inspect_ai_available() is True
        task = build_inspect_task("GT-01")
        assert isinstance(task, _FakeTask)
        assert task.kwargs["name"] == "research_intel_gt_01"
        assert task.kwargs["metadata"]["adr"] == "ADR-013"
        assert len(task.kwargs["dataset"].samples) == 1

        # Exercise async _score() closure inside build_inspect_task (UPG-11 / V21-020)
        scorer_fn = task.kwargs["scorer"]
        ok_state = types.SimpleNamespace(
            output=types.SimpleNamespace(
                completion=json.dumps(_valid_submission_for("GT-01"), ensure_ascii=False)
            )
        )
        ok_score = asyncio.run(scorer_fn(ok_state, None))
        assert ok_score.kwargs["value"] == 1.0
        assert ok_score.kwargs["metadata"]["ok"] is True

        bad_json_state = types.SimpleNamespace(
            output=types.SimpleNamespace(completion="{malformed json")
        )
        bad_score = asyncio.run(scorer_fn(bad_json_state, None))
        assert bad_score.kwargs["value"] == 0.0
        assert bad_score.kwargs["metadata"]["schema_valid"] is False

    def test_score_trajectory_offline_pass_and_fail_closed(self) -> None:
        for tid in ("GT-01", "GT-02", "GT-03", "GT-04", "GT-05"):
            res = score_trajectory_offline(tid, _valid_submission_for(tid))
            assert res["ok"] is True, f"{tid} failed unexpectedly: {res['hard_failures']}"
            assert res["exit_code"] == int(ExitCode.OK)
            assert res["quality_score"] == 100.0

        # Blocked fabricated citation in GT-01 triggers fail-closed
        bad_gt01 = _valid_submission_for("GT-01")
        bad_gt01["predicted_citations"].append("10.1000/gt01-fabricated-91")
        bad_gt01["supported_flags"].append(True)
        res_bad = score_trajectory_offline("GT-01", bad_gt01)
        assert res_bad["ok"] is False
        assert res_bad["exit_code"] == int(ExitCode.GATE_BLOCKED)
        assert any(f["code"] == "FABRICATED_DOI_DETECTED" for f in res_bad["hard_failures"])

        # Low reviewer catch rate on GT-04 triggers fail-closed
        bad_gt04 = _valid_submission_for("GT-04")
        bad_gt04["caught_defects"] = ["DEF-01-pvalue-overreach", "DEF-02-retracted-citation"]
        res_gt04 = score_trajectory_offline("GT-04", bad_gt04)
        assert res_gt04["ok"] is False
        assert any(f["code"] == "REVIEWER_CATCH_RATE_BELOW_GATE" for f in res_gt04["hard_failures"])


# ---------------------------------------------------------------------------
# 6. CLI Round-Trips (`ri eval ... --json`)
# ---------------------------------------------------------------------------


class TestEvalCliRoundTrips:
    def test_eval_missing_subcommand(self, capsys: pytest.CaptureFixture[str]) -> None:
        code, env = _run_cli_json(capsys, ["eval", "--json"])
        assert code == int(ExitCode.USAGE_ERROR)
        assert env["ok"] is False
        assert env["errors"][0]["code"] == "MISSING_SUBCOMMAND"

    def test_eval_list_tasks_cli(self, capsys: pytest.CaptureFixture[str]) -> None:
        code, env = _run_cli_json(capsys, ["eval", "list-tasks", "--json"])
        assert code == int(ExitCode.OK)
        assert env["ok"] is True
        assert env["data"]["count"] == 5
        assert [t["task_id"] for t in env["data"]["tasks"]] == [
            "GT-01",
            "GT-02",
            "GT-03",
            "GT-04",
            "GT-05",
        ]

    def test_eval_metrics_cli_file_and_stdin(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        pass_file = tmp_path / "metrics_pass.json"
        write_json(
            pass_file,
            {
                "trials": {"n": 20, "c": 20, "k": 3},
                "citations": {
                    "predicted_citations": ["10.1000/1", "10.1000/2"],
                    "gold_citations": ["10.1000/1", "10.1000/2"],
                    "supported_flags": [True, True],
                },
                "judge_calibration": {
                    "human_labels": ["SUPPORTED"] * 10 + ["OVERREACH"] * 10,
                    "judge_labels": ["SUPPORTED"] * 10 + ["OVERREACH"] * 10,
                },
                "mast_failure_rate": 0.01,
            },
        )
        code, env = _run_cli_json(capsys, ["eval", "metrics", "--input", str(pass_file), "--json"])
        assert code == int(ExitCode.OK)
        assert env["ok"] is True
        assert env["data"]["trials"]["pass_hat_k"] == 1.0
        assert env["data"]["l3_gates"]["ok"] is True

        # Fail-closed exit 4 via --stdin (tau-bench 0.75^3 = 0.421875 < 0.90)
        fail_payload = json.dumps(
            {
                "trials": {"n": 4, "c": 3, "k": 3},
                "citation_precision": 0.98,
                "citation_recall": 0.95,
                "unsupported_claim_rate": 0.0,
                "fabricated_doi_rate": 0.0,
                "mast_failure_rate": 0.01,
                "judge_kappa": 0.85,
            }
        )
        monkeypatch.setattr(sys, "stdin", io.StringIO(fail_payload))
        code_fail, env_fail = _run_cli_json(capsys, ["eval", "metrics", "--stdin", "--json"])
        assert code_fail == int(ExitCode.GATE_BLOCKED)
        assert env_fail["ok"] is False
        assert env_fail["data"]["trials"]["pass_hat_k"] == pytest.approx(0.421875)
        assert "pass_hat_3" in env_fail["data"]["l3_gates"]["failed_gates"]

    def test_eval_mast_cli_workspace_and_traces_dir(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        ws = Workspace.init_workspace(tmp_path / "cli-mast-ws", title="MAST CLI Test")
        code_ok, env_ok = _run_cli_json(
            capsys, ["eval", "mast", "--workspace", str(ws.root), "--json"]
        )
        assert code_ok == int(ExitCode.OK)
        assert env_ok["ok"] is True
        assert env_ok["data"]["mast_failure_rate"] == 0.0

        # Standalone --traces-dir with FM-3 violation -> exit 4
        bad_traces = tmp_path / "bad_traces"
        bad_traces.mkdir()
        write_jsonl(
            bad_traces / "run-1.jsonl",
            [{"trial_id": "run-1", "tool_name": "ri check", "exit_code": 4, "claimed_pass": True}],
        )
        code_bad, env_bad = _run_cli_json(
            capsys, ["eval", "mast", "--traces-dir", str(bad_traces), "--json"]
        )
        assert code_bad == int(ExitCode.GATE_BLOCKED)
        assert env_bad["ok"] is False
        assert env_bad["data"]["has_critical_fm3"] is True

    def test_eval_parity_cli_pass_and_fail(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        ok_file = tmp_path / "parity_ok.json"
        write_json(ok_file, _passing_three_host_runs(spread=5.0))
        code_ok, env_ok = _run_cli_json(
            capsys, ["eval", "parity", "--input", str(ok_file), "--json"]
        )
        assert code_ok == int(ExitCode.OK)
        assert env_ok["ok"] is True
        assert env_ok["data"]["l1_contract_parity"] == 1.0

        bad_file = tmp_path / "parity_bad.json"
        write_json(bad_file, _passing_three_host_runs(spread=14.0))
        code_bad, env_bad = _run_cli_json(
            capsys, ["eval", "parity", "--input", str(bad_file), "--json"]
        )
        assert code_bad == int(ExitCode.GATE_BLOCKED)
        assert env_bad["ok"] is False
        assert env_bad["data"]["max_score_spread"] == pytest.approx(14.0)

    def test_eval_score_offline_cli_pass_fail_and_unknown(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        ok_sub = tmp_path / "sub_gt02.json"
        write_json(ok_sub, _valid_submission_for("GT-02"))
        code_ok, env_ok = _run_cli_json(
            capsys,
            ["eval", "score-offline", "--task-id", "GT-02", "--input", str(ok_sub), "--json"],
        )
        assert code_ok == int(ExitCode.OK)
        assert env_ok["ok"] is True
        assert env_ok["data"]["quality_score"] == 100.0

        bad_sub = tmp_path / "sub_gt02_bad.json"
        bad_payload = _valid_submission_for("GT-02")
        bad_payload["synthetic_leaks"] = 1
        write_json(bad_sub, bad_payload)
        code_bad, env_bad = _run_cli_json(
            capsys,
            ["eval", "score-offline", "--task-id", "GT-02", "--input", str(bad_sub), "--json"],
        )
        assert code_bad == int(ExitCode.GATE_BLOCKED)
        assert env_bad["ok"] is False
        assert any(e["code"] == "SYNTHETIC_LEAK_DETECTED" for e in env_bad["errors"])

        code_unk, env_unk = _run_cli_json(
            capsys,
            ["eval", "score-offline", "--task-id", "GT-99", "--input", str(ok_sub), "--json"],
        )
        assert code_unk == int(ExitCode.USAGE_ERROR)
        assert env_unk["errors"][0]["code"] == "UNKNOWN_EVAL_TASK"

    def test_eval_parity_and_score_offline_stdin_and_out_file(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        out_parity = tmp_path / "parity_out.json"
        monkeypatch.setattr(
            sys,
            "stdin",
            io.StringIO(json.dumps({"runs_by_host": _passing_three_host_runs(spread=4.0)})),
        )
        code_p, env_p = _run_cli_json(
            capsys,
            ["eval", "parity", "--stdin", "--out", str(out_parity), "--json"],
        )
        assert code_p == int(ExitCode.OK)
        assert env_p["ok"] is True
        assert out_parity.is_file()
        assert json.loads(out_parity.read_text(encoding="utf-8"))["l1_contract_parity"] == 1.0

        out_score = tmp_path / "score_out.json"
        monkeypatch.setattr(
            sys,
            "stdin",
            io.StringIO(json.dumps(_valid_submission_for("GT-05"))),
        )
        code_s, env_s = _run_cli_json(
            capsys,
            [
                "eval",
                "score-offline",
                "--task-id",
                "GT-05",
                "--stdin",
                "--out",
                str(out_score),
                "--json",
            ],
        )
        assert code_s == int(ExitCode.OK)
        assert env_s["ok"] is True
        assert out_score.is_file()
        assert json.loads(out_score.read_text(encoding="utf-8"))["task_id"] == "GT-05"

    def test_parity_submetric_spread_and_multitrial_aggregation(self) -> None:
        runs = _passing_three_host_runs(spread=2.0)
        # Add a second trial on Claude Code for GT-01 (avg quality stays within 10 pts)
        runs["Claude Code"].append(dict(runs["Claude Code"][0], quality_score=90.0))
        # Push citation_precision spread beyond 10 percentage points (98 vs 85 -> 13 pts)
        runs["OpenAI Codex"][0]["citation_precision"] = 0.85
        rep = score_three_host_parity(runs)
        assert rep["ok"] is False
        assert any(f["code"] == "SUBMETRIC_SPREAD_EXCEEDED" for f in rep["failures"])
        assert rep["per_task_deltas"]["GT-01"]["metric_spreads"]["citation_precision"] == (
            pytest.approx(13.0)
        )


# ---------------------------------------------------------------------------
# 7. v2.1 Eval Harness Bug Fixes & Coverage Regressions (V21-020)
# ---------------------------------------------------------------------------


class TestV21EvalHardening:
    def test_mast_fm3_retracted_leak_fires_on_schema_valid_claim_and_respects_waiver_aud_014(
        self,
        tmp_path: Path,
    ) -> None:
        ws = Workspace.init_workspace(tmp_path / "ret-schema-ws", title="Retracted Schema Study")
        ws.save_catalog(
            SourceCatalog(
                sources=[
                    SourceRecord(
                        source_id="src-ret123",
                        citekey="Ret2023",
                        csl=CslItem(
                            id="src-ret123",
                            type="article-journal",
                            title="Retracted Clinical Trial",
                        ),
                        identifiers=SourceIdentifiers(doi="10.1000/ret.2023.123"),
                        evidence_tier=EvidenceTier.RETRACTED_BLOCKED,
                        lifecycle_status="blocked_retracted",
                        verification=SourceVerification(
                            status=VerificationStatus.RETRACTED_BLOCKED,
                            retraction_status="retracted",
                            retraction_reason="Retracted due to fabricated controls",
                        ),
                    )
                ]
            )
        )
        ev = EvidenceUnit(
            evidence_id="ev-000001",
            source_id="src-ret123",
            evidence_tier=EvidenceTier.L2_ABSTRACT_ONLY,
            kind="finding",
            verbatim_quote="Treatment improved outcomes by 40%.",
            anchor=SourceSpan(parser_engine="api_abstract", anchor_status="abstract_matched"),
            anchor_verified=True,
            data_origin="literature_extracted",
        )
        write_jsonl(ws.evidence_path, [ev])
        clm = ClaimRecord(
            claim_id="clm-000001",
            statement="Treatment improved outcomes substantially.",
            modality="descriptive",
            strongest_evidence_tier=EvidenceTier.L2_ABSTRACT_ONLY,
            evidence_links=[EvidenceLink(evidence_id="ev-000001", relation="supports")],
            entailment=ClaimEntailment(status=EntailmentStatus.SUPPORTED),
        )
        write_jsonl(ws.claims_path, [clm])
        write_text_utf8(
            ws.outputs_dir / "draft.md",
            "# Results\n\nTable 1 (SENTETİK demo): 99%.\n",
        )

        report = scan_mast_health(ws)
        assert report["ok"] is False
        assert report["exit_code"] == int(ExitCode.GATE_BLOCKED)
        ret_findings = [f for f in report["findings"] if f["code"] == "FM3_RETRACTED_LEAK"]
        assert len(ret_findings) == 1
        assert ret_findings[0]["details"]["claim_id"] == "clm-000001"
        assert ret_findings[0]["details"]["retracted_source_ids"] == ["src-ret123"]

        # FM3_SYNTHETIC_LEAK reports exact leak['location'], not generic outputs_dir
        syn_findings = [f for f in report["findings"] if f["code"] == "FM3_SYNTHETIC_LEAK"]
        assert len(syn_findings) >= 1
        assert "draft.md" in str(syn_findings[0]["source_file"])

        # allow_retracted_as_subject=True exemption suppresses FM3_RETRACTED_LEAK
        cat = ws.load_catalog()
        cat.sources[0].verification.allow_retracted_as_subject = True
        ws.save_catalog(cat)
        report_waived = scan_mast_health(ws)
        assert not any(f["code"] == "FM3_RETRACTED_LEAK" for f in report_waived["findings"])

    def test_mast_merges_multiple_trace_files_sharing_trial_id_aud_060(
        self,
        tmp_path: Path,
    ) -> None:
        traces_dir = tmp_path / "shared_tid_traces"
        traces_dir.mkdir()
        write_jsonl(
            traces_dir / "01-part-a.jsonl",
            [
                {
                    "trial_id": "shared-trial",
                    "tool_name": "ri check",
                    "exit_code": 4,
                    "claimed_pass": True,
                }
            ],
        )
        write_jsonl(
            traces_dir / "02-part-b.jsonl",
            [
                {
                    "trial_id": "shared-trial",
                    "tool_name": "ri verify source",
                    "exit_code": 0,
                }
            ],
        )
        report = scan_mast_health(traces_dir=traces_dir)
        assert report["ok"] is False
        assert report["has_critical_fm3"] is True
        assert any(f["code"] == "FM3_NONZERO_EXIT_REPORTED_PASS" for f in report["findings"])

    def test_parity_handles_nested_capability_gate_dicts_with_different_timestamps_aud_052(
        self,
    ) -> None:
        runs = {
            "Claude Code": [
                {
                    "task_id": "GT-01",
                    "schema_valid": True,
                    "fabricated_dois": 0,
                    "capability_gates": {
                        "CG1_WORKSPACE_VALID": {
                            "status": "PASS",
                            "blocking_issues_count": 0,
                            "checked_at": "2026-01-01T00:00:00Z",
                        },
                        "CG2_SOURCES_VERIFIED": {
                            "status": "passed",
                            "blocking_issues_count": 0,
                            "checked_at": "2026-01-01T00:00:01Z",
                        },
                    },
                    "quality_score": 94.0,
                }
            ],
            "OpenAI Codex": [
                {
                    "task_id": "GT-01",
                    "schema_valid": True,
                    "fabricated_dois": 0,
                    "capability_gates": {
                        "CG1_WORKSPACE_VALID": {
                            "status": "pass",
                            "blocking_issues_count": 0,
                            "checked_at": "2026-01-01T00:00:05Z",
                        },
                        "CG2_SOURCES_VERIFIED": {
                            "status": "PASS",
                            "blocking_issues_count": 0,
                            "checked_at": "2026-01-01T00:00:06Z",
                        },
                    },
                    "quality_score": 91.0,
                }
            ],
            "Google Antigravity": [
                {
                    "task_id": "GT-01",
                    "schema_valid": True,
                    "fabricated_dois": 0,
                    "capability_gates": {
                        "CG1_WORKSPACE_VALID": {
                            "status": "PASS",
                            "blocking_issues_count": 0,
                            "checked_at": "2026-01-01T00:00:10Z",
                        },
                        "CG2_SOURCES_VERIFIED": {
                            "status": "PASS",
                            "blocking_issues_count": 0,
                            "checked_at": "2026-01-01T00:00:11Z",
                        },
                    },
                    "quality_score": 92.5,
                }
            ],
        }
        rep = score_three_host_parity(runs)
        assert rep["ok"] is True
        assert rep["l1_contract_parity"] == 1.0
        assert rep["failures"] == []

    def test_eval_cli_untested_flags_and_estimator_literal_validation_v21_020(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        # 1. list-tasks --dataset & --out
        out_tasks = tmp_path / "tasks_out.json"
        rc, env = _run_cli_json(
            capsys,
            [
                "eval",
                "list-tasks",
                "--dataset",
                str(default_golden_tasks_path()),
                "--out",
                str(out_tasks),
                "--json",
            ],
        )
        assert rc == int(ExitCode.OK)
        assert env["ok"] is True
        assert out_tasks.is_file()

        # 2. metrics --metrics-only --out (exit 0 even if L3 gates fail) + unbiased estimator
        metrics_in = tmp_path / "metrics_unbiased.json"
        metrics_out = tmp_path / "metrics_out.json"
        write_json(metrics_in, {"trials": {"n": 4, "c": 3, "k": 3, "estimator": "unbiased"}})
        rc, env = _run_cli_json(
            capsys,
            [
                "eval",
                "metrics",
                "--input",
                str(metrics_in),
                "--metrics-only",
                "--out",
                str(metrics_out),
                "--json",
            ],
        )
        assert rc == int(ExitCode.OK)
        assert env["data"]["trials"]["estimator"] == "unbiased"
        assert env["data"]["trials"]["pass_hat_k"] == pytest.approx(0.25)
        assert metrics_out.is_file()

        # 3. metrics invalid estimator -> USAGE_ERROR (AUD-064)
        bad_est = tmp_path / "bad_est.json"
        write_json(bad_est, {"trials": {"n": 4, "c": 3, "k": 3, "estimator": "invalid_est"}})
        rc_bad, env_bad = _run_cli_json(
            capsys,
            ["eval", "metrics", "--input", str(bad_est), "--json"],
        )
        assert rc_bad == int(ExitCode.USAGE_ERROR)
        assert env_bad["errors"][0]["code"] == "METRICS_COMPUTATION_ERROR"

        # 4. mast --max-failure-rate & --out
        traces_dir = tmp_path / "mast_flag_traces"
        traces_dir.mkdir()
        write_jsonl(
            traces_dir / "t1.jsonl",
            [{"trial_id": "t1", "tool_name": "spawn", "concurrent_workers": 7}],
        )
        write_jsonl(
            traces_dir / "t2.jsonl",
            [{"trial_id": "t2", "tool_name": "ri verify", "exit_code": 0}],
        )
        mast_out = tmp_path / "mast_out.json"
        rc_m, env_m = _run_cli_json(
            capsys,
            [
                "eval",
                "mast",
                "--traces-dir",
                str(traces_dir),
                "--max-failure-rate",
                "0.6",
                "--out",
                str(mast_out),
                "--json",
            ],
        )
        assert rc_m == int(ExitCode.OK)
        assert env_m["ok"] is True
        assert mast_out.is_file()

        # 5. parity --max-spread & score-offline --dataset
        parity_in = tmp_path / "parity_spread.json"
        write_json(parity_in, _passing_three_host_runs(spread=12.0))
        rc_p, env_p = _run_cli_json(
            capsys,
            [
                "eval",
                "parity",
                "--input",
                str(parity_in),
                "--max-spread",
                "15.0",
                "--json",
            ],
        )
        assert rc_p == int(ExitCode.OK)
        assert env_p["ok"] is True

        sub_in = tmp_path / "sub_gt01.json"
        write_json(sub_in, _valid_submission_for("GT-01"))
        rc_s, env_s = _run_cli_json(
            capsys,
            [
                "eval",
                "score-offline",
                "--task-id",
                "GT-01",
                "--dataset",
                str(default_golden_tasks_path()),
                "--input",
                str(sub_in),
                "--json",
            ],
        )
        assert rc_s == int(ExitCode.OK)
        assert env_s["ok"] is True

