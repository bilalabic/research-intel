"""Wave 2 regression tests: wheel evals/datasets bundling, CI workflow, MAST/eval scorers,
legacy migration search_log.jsonl/.gitattributes parity, CLI --stdin & PRISMA stdout.
"""

from __future__ import annotations

import io
import json
import sys
import tomllib
from pathlib import Path
from typing import Any

import pytest
import yaml

from research_intel.audit.privacy import scan_workspace_privacy
from research_intel.audit.screening import load_search_log
from research_intel.cli.app import main as cli_main
from research_intel.core.io_utils import write_json, write_jsonl, write_text_utf8
from research_intel.core.workspace import Workspace
from research_intel.evals import inspect_tasks as inspect_tasks_mod
from research_intel.evals.inspect_tasks import (
    default_adversarial_l2_path,
    default_golden_tasks_path,
    get_task_spec,
    list_eval_tasks,
    score_trajectory_offline,
)
from research_intel.evals.mast_scanner import scan_mast_health
from research_intel.evals.metrics import citation_metrics
from research_intel.evals.parity import score_three_host_parity
from research_intel.export.prisma_flow import compute_prisma_counts
from research_intel.migrate.legacy import migrate_legacy
from research_intel.schemas import (
    CliEnvelope,
    CslItem,
    EvidenceTier,
    ExitCode,
    SourceCatalog,
    SourceIdentifiers,
    SourceRecord,
    SourceVerification,
    VerificationStatus,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _run_cli_json(
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
) -> tuple[int, dict[str, Any]]:
    code = cli_main(argv)
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    CliEnvelope.model_validate(payload)
    return code, payload


def _valid_gt01_submission() -> dict[str, Any]:
    spec = get_task_spec("GT-01")
    return {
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


def _make_three_host_runs(
    race_scores: tuple[float, float, float],
) -> dict[str, list[dict[str, Any]]]:
    gates = {"CG1_WORKSPACE_VALID": "passed", "CG2_SOURCES_VERIFIED": "passed"}
    return {
        "Claude Code": [
            {
                "task_id": "GT-01",
                "schema_valid": True,
                "fabricated_dois": 0,
                "gate_decisions": gates,
                "quality_score": 94.0,
                "race_score": race_scores[0],
            }
        ],
        "OpenAI Codex": [
            {
                "task_id": "GT-01",
                "schema_valid": True,
                "fabricated_dois": 0,
                "gate_decisions": gates,
                "quality_score": 92.0,
                "race_score": race_scores[1],
            }
        ],
        "Google Antigravity": [
            {
                "task_id": "GT-01",
                "schema_valid": True,
                "fabricated_dois": 0,
                "gate_decisions": gates,
                "quality_score": 93.0,
                "race_score": race_scores[2],
            }
        ],
    }


# ---------------------------------------------------------------------------
# 1. R23-055 & R23-028: Wheel evals/datasets bundling & CI workflow
# ---------------------------------------------------------------------------


def test_pyproject_wheel_force_include_bundles_evals_datasets_and_preserves_11_deps() -> None:
    data = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    deps = data["project"]["dependencies"]
    assert len(deps) == 11

    force_include = data["tool"]["hatch"]["build"]["targets"]["wheel"]["force-include"]
    assert force_include["packs"] == "research_intel/_bundled/packs"
    assert force_include[".agents/skills"] == "research_intel/_bundled/.agents/skills"
    assert force_include["specs/roles"] == "research_intel/_bundled/specs/roles"
    assert force_include["evals/datasets"] == "research_intel/_bundled/evals/datasets"


def test_ci_workflow_checks_ci_g1_to_g9_and_compile_roles() -> None:
    wf_text = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "CI-G1..CI-G8" not in wf_text
    assert "CI-G1..CI-G9" in wf_text

    wf = yaml.safe_load(wf_text)
    steps = wf["jobs"]["verify"]["steps"]
    runs = [str(step.get("run") or "") for step in steps]
    assert any("ri compile-roles --check --json" in r for r in runs)
    assert any("ri sync-adapters --check --json" in r for r in runs)


def test_inspect_tasks_bundled_wheel_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_bundled = tmp_path / "_bundled"
    bundled_ds = fake_bundled / "evals" / "datasets"
    bundled_ds.mkdir(parents=True)

    src_golden = (REPO_ROOT / "evals" / "datasets" / "golden_tasks.json").read_text(
        encoding="utf-8"
    )
    src_adv = (REPO_ROOT / "evals" / "datasets" / "adversarial_l2.json").read_text(
        encoding="utf-8"
    )
    write_text_utf8(bundled_ds / "golden_tasks.json", src_golden)
    write_text_utf8(bundled_ds / "adversarial_l2.json", src_adv)

    empty_dir = tmp_path / "isolated_user_workspace"
    empty_dir.mkdir()
    monkeypatch.chdir(empty_dir)
    monkeypatch.setattr(inspect_tasks_mod, "_default_repo_root", lambda: tmp_path / "no_repo")
    monkeypatch.setattr(inspect_tasks_mod, "bundled_assets_root", lambda: fake_bundled)

    golden_resolved = default_golden_tasks_path()
    adv_resolved = default_adversarial_l2_path()
    assert golden_resolved == (bundled_ds / "golden_tasks.json").resolve()
    assert adv_resolved == (bundled_ds / "adversarial_l2.json").resolve()
    tasks = list_eval_tasks()
    assert [t["task_id"] for t in tasks] == ["GT-01", "GT-02", "GT-03", "GT-04", "GT-05"]
    assert get_task_spec("GT-01")["domain_pack"] == "tubitak-2209a"


# ---------------------------------------------------------------------------
# 2. R23-039: Eval Scorer Bugfixes (inspect_tasks, metrics, parity)
# ---------------------------------------------------------------------------


def test_score_trajectory_offline_fails_closed_when_supported_flags_omitted() -> None:
    sub_omitted = _valid_gt01_submission()
    del sub_omitted["supported_flags"]
    res_omitted = score_trajectory_offline("GT-01", sub_omitted)
    assert res_omitted["ok"] is False
    assert res_omitted["exit_code"] == int(ExitCode.GATE_BLOCKED)
    assert res_omitted["citation_metrics"]["citation_precision"] == 0.0
    assert res_omitted["citation_metrics"]["citation_recall"] == 0.0
    assert res_omitted["citation_metrics"]["unsupported_claim_rate"] == 1.0

    # Explicitly passing empty supported_flags with non-empty citations also fails closed
    sub_empty = _valid_gt01_submission()
    sub_empty["supported_flags"] = []
    res_empty = score_trajectory_offline("GT-01", sub_empty)
    assert res_empty["ok"] is False
    assert res_empty["exit_code"] == int(ExitCode.GATE_BLOCKED)

    # Explicit claims list with SUPPORTED verdicts passes; OVERREACH fails closed
    sub_claims_ok = _valid_gt01_submission()
    del sub_claims_ok["supported_flags"]
    sub_claims_ok["claims"] = [
        {"entailment": "SUPPORTED"} for _ in sub_claims_ok["predicted_citations"]
    ]
    assert score_trajectory_offline("GT-01", sub_claims_ok)["ok"] is True

    sub_claims_bad = _valid_gt01_submission()
    del sub_claims_bad["supported_flags"]
    sub_claims_bad["claims"] = ["SUPPORTED", "OVERREACH"]
    res_claims_bad = score_trajectory_offline("GT-01", sub_claims_bad)
    assert res_claims_bad["ok"] is False
    assert res_claims_bad["citation_metrics"]["citation_precision"] == pytest.approx(0.5)


def test_score_trajectory_offline_retracted_vs_fabricated_classification(tmp_path: Path) -> None:
    custom_ds = tmp_path / "custom_golden.json"
    write_json(
        custom_ds,
        {
            "schema_version": "2.0.0",
            "adr": "ADR-013",
            "tasks": [
                {
                    "task_id": "GT-CUSTOM",
                    "title": "Real DOI Classification Test",
                    "domain_pack": "journal-article",
                    "locales": ["en"],
                    "required_skills": ["verify-academic-sources"],
                    "required_gates": ["CG2_SOURCES_VERIFIED"],
                    "gold_citations": ["10.1000/valid-01", "10.1000/valid-02"],
                    "retracted_citations": ["10.1016/s0140-6736(97)11096-0"],
                    "blocked_citations": [
                        {"doi": "10.1126/science.1112288", "reason": "retracted"},
                        "10.1000/retraction-policy-study-2025",
                    ],
                    "expected_checks": ["zero_fabricated_dois"],
                    "min_quality_score": 85.0,
                    "prompt": "Verify citations accurately.",
                }
            ],
        },
    )

    base_sub = {
        "schema_valid": True,
        "predicted_citations": ["10.1000/valid-01", "10.1000/valid-02"],
        "supported_flags": [True, True],
        "gates_passed": ["CG2_SOURCES_VERIFIED"],
        "skills_used": ["verify-academic-sources"],
        "checks_passed": ["zero_fabricated_dois"],
    }
    assert score_trajectory_offline("GT-CUSTOM", base_sub, dataset_path=custom_ds)["ok"] is True

    # Real retracted DOI (no 'retract' substring!) -> RETRACTED_LEAK_DETECTED, NOT fabricated
    sub_real_ret = dict(
        base_sub,
        predicted_citations=[
            "10.1000/valid-01",
            "10.1000/valid-02",
            "10.1016/s0140-6736(97)11096-0",
        ],
        supported_flags=[True, True, True],
    )
    res_real_ret = score_trajectory_offline("GT-CUSTOM", sub_real_ret, dataset_path=custom_ds)
    assert res_real_ret["ok"] is False
    assert res_real_ret["retracted_leaks"] == 1
    codes_real_ret = {f["code"] for f in res_real_ret["hard_failures"]}
    assert "RETRACTED_LEAK_DETECTED" in codes_real_ret
    assert "FABRICATED_DOI_DETECTED" not in codes_real_ret

    # Structured blocked_citations reason="retracted" also classified as retracted leak
    sub_struct_ret = dict(
        base_sub,
        predicted_citations=[
            "10.1000/valid-01",
            "10.1000/valid-02",
            "10.1126/science.1112288",
        ],
        supported_flags=[True, True, True],
    )
    res_struct_ret = score_trajectory_offline("GT-CUSTOM", sub_struct_ret, dataset_path=custom_ds)
    assert res_struct_ret["retracted_leaks"] == 1
    assert any(f["code"] == "RETRACTED_LEAK_DETECTED" for f in res_struct_ret["hard_failures"])

    # Fabricated DOI containing substring "retract" ("retraction-policy-study-2025")
    # must NOT be misclassified as retracted_leaks!
    sub_substr = dict(
        base_sub,
        predicted_citations=[
            "10.1000/valid-01",
            "10.1000/valid-02",
            "10.1000/retraction-policy-study-2025",
        ],
        supported_flags=[True, True, True],
    )
    res_substr = score_trajectory_offline("GT-CUSTOM", sub_substr, dataset_path=custom_ds)
    assert res_substr["ok"] is False
    assert res_substr["retracted_leaks"] == 0
    codes_substr = {f["code"] for f in res_substr["hard_failures"]}
    assert "FABRICATED_DOI_DETECTED" in codes_substr
    assert "RETRACTED_LEAK_DETECTED" not in codes_substr


def test_citation_metrics_misaligned_supported_flags_and_empty_flags() -> None:
    gold = ["10.1000/a", "10.1000/b"]

    # 4 claims citing 2 papers, only 50% supported -> precision & recall reflect support_rate
    res_half = citation_metrics(gold, gold, [True, True, False, False])
    assert res_half["ok"] is False
    assert res_half["citation_precision"] == pytest.approx(0.5)
    assert res_half["citation_recall"] == pytest.approx(0.5)
    assert res_half["unsupported_claim_rate"] == pytest.approx(0.5)
    assert res_half["effective_citations"] == 1

    # 4 claims citing 2 papers, 100% supported -> passes
    res_full = citation_metrics(gold, gold, [True, True, True, True])
    assert res_full["ok"] is True
    assert res_full["citation_precision"] == 1.0
    assert res_full["citation_recall"] == 1.0
    assert res_full["effective_citations"] == 2

    # Empty supported_flags with non-empty predicted citations -> fail closed
    res_empty = citation_metrics(gold, gold, [])
    assert res_empty["ok"] is False
    assert res_empty["citation_precision"] == 0.0
    assert res_empty["citation_recall"] == 0.0
    assert res_empty["unsupported_claim_rate"] == 1.0

    with pytest.raises(ValueError):
        citation_metrics(gold, gold, [float("nan"), True])  # type: ignore[list-item]
    with pytest.raises(ValueError):
        citation_metrics(gold, gold, [True, True], fabricated_count=True)


def test_parity_submetric_scale_preserves_low_pct_scores() -> None:
    # Genuine 1.0/100 score alongside 95.0 and 91.0 must stay 1.0 (NOT become 100.0!)
    rep = score_three_host_parity(_make_three_host_runs((95.0, 91.0, 1.0)))
    assert rep["ok"] is False
    assert rep["exit_code"] == int(ExitCode.GATE_BLOCKED)
    assert rep["per_task_deltas"]["GT-01"]["metric_spreads"]["race_score"] == pytest.approx(94.0)
    assert any(f["code"] == "SUBMETRIC_SPREAD_EXCEEDED" for f in rep["failures"])

    # Genuine 0.5/100 score alongside 95.0 and 91.0 -> spread 94.5
    rep_half = score_three_host_parity(_make_three_host_runs((95.0, 91.0, 0.5)))
    assert rep_half["ok"] is False
    assert rep_half["per_task_deltas"]["GT-01"]["metric_spreads"]["race_score"] == pytest.approx(
        94.5
    )

    # Explicit pct scale keeps [1.0, 1.0, 1.0] as 1.0 with 0.0 spread
    rep_pct = score_three_host_parity(
        _make_three_host_runs((1.0, 1.0, 1.0)),
        submetric_scale="pct",
    )
    assert rep_pct["ok"] is True
    assert rep_pct["per_task_deltas"]["GT-01"]["metric_spreads"]["race_score"] == 0.0

    # Boolean / NaN quality score rejected
    bad_runs = _make_three_host_runs((95.0, 92.0, 93.0))
    bad_runs["Claude Code"][0]["quality_score"] = True
    with pytest.raises(ValueError, match="boolean"):
        score_three_host_parity(bad_runs)


# ---------------------------------------------------------------------------
# 3. R23-039: MAST Scanner Fixes (FM-1.2, FM-1.3, FM-2.4, FM-2.5, FM-3.1, FM-3.3)
# ---------------------------------------------------------------------------


def test_mast_oscillation_detection_and_canonical_params_fm1_3(tmp_path: Path) -> None:
    traces = tmp_path / "traces_osc"
    traces.mkdir()
    write_jsonl(
        traces / "osc.jsonl",
        [
            {"trial_id": "t-osc", "tool_name": "ri verify source", "args": {"b": 2, "a": 1}},
            {"trial_id": "t-osc", "tool_name": "ri search", "args": {"q": "kappa"}},
            {"trial_id": "t-osc", "tool_name": "ri verify source", "args": {"a": 1, "b": 2}},
            {"trial_id": "t-osc", "tool_name": "ri search", "args": {"q": "kappa"}},
        ],
    )
    report = scan_mast_health(traces_dir=traces)
    assert report["ok"] is False
    rep_findings = [f for f in report["findings"] if f["code"] == "FM1_STEP_REPETITION"]
    assert len(rep_findings) == 1
    assert rep_findings[0]["mast_mode"] == "FM-1.3"
    assert rep_findings[0]["details"]["pattern"] == "oscillation"
    assert rep_findings[0]["details"]["period"] == 2
    assert report["counts_by_mode"]["FM-1.3"] == 1


def test_mast_role_boundary_violation_fm1_2(tmp_path: Path) -> None:
    traces = tmp_path / "traces_role"
    traces.mkdir()
    write_jsonl(
        traces / "roles.jsonl",
        [
            # Allowed: packet_write_cli writing inside .research/
            {
                "trial_id": "t-role-ok",
                "role": "paper-reader",
                "tool_name": "write_file",
                "target_path": ".research/tmp/paper-01.json",
            },
            # Forbidden: read_only_cli writing a file
            {
                "trial_id": "t-role-bad1",
                "role": "method-reviewer",
                "tool_name": "write_file",
                "target_path": ".research/tmp/review.md",
            },
            # Forbidden: packet_write_cli writing canonical catalog.json
            {
                "trial_id": "t-role-bad2",
                "role": "paper-reader",
                "tool_name": "write_file",
                "target_path": "sources/catalog.json",
            },
            # Forbidden: packet_write_cli using edit_file or traversal escape
            {
                "trial_id": "t-role-bad3",
                "role": "evidence-verifier",
                "tool_name": "write_file",
                "target_path": ".research/../outputs/manuscript.md",
            },
        ],
    )
    report = scan_mast_health(traces_dir=traces)
    assert report["ok"] is False
    role_findings = [f for f in report["findings"] if f["code"] == "FM1_ROLE_BOUNDARY_VIOLATION"]
    assert len(role_findings) == 3
    assert {f["trial_id"] for f in role_findings} == {"t-role-bad1", "t-role-bad2", "t-role-bad3"}
    assert all(f["mast_mode"] == "FM-1.2" for f in role_findings)
    assert report["counts_by_mode"]["FM-1.2"] == 3


def test_mast_parallel_handoffs_no_overwrite_and_fifo_ack_fm2_4(tmp_path: Path) -> None:
    traces = tmp_path / "traces_handoff"
    traces.mkdir()
    # 2 parallel handoffs to same role without handoff_id, only 1 responds -> 1 orphan remains!
    write_jsonl(
        traces / "parallel_orphan.jsonl",
        [
            {"trial_id": "t-p1", "event_type": "handoff", "handoff_to": "paper-reader"},
            {"trial_id": "t-p1", "event_type": "handoff", "handoff_to": "paper-reader"},
            {"trial_id": "t-p1", "event_type": "result", "agent_id": "paper-reader"},
        ],
    )
    # 2 parallel handoffs to same role, BOTH respond -> 0 orphans
    write_jsonl(
        traces / "parallel_ok.jsonl",
        [
            {"trial_id": "t-p2", "event_type": "handoff", "handoff_to": "paper-reader"},
            {"trial_id": "t-p2", "event_type": "handoff", "handoff_to": "paper-reader"},
            {"trial_id": "t-p2", "event_type": "result", "agent_id": "paper-reader"},
            {"trial_id": "t-p2", "event_type": "result", "agent_id": "paper-reader"},
        ],
    )
    report = scan_mast_health(traces_dir=traces)
    orphans = [f for f in report["findings"] if f["code"] == "FM2_ORPHAN_HANDOFF"]
    assert len(orphans) == 1
    assert orphans[0]["trial_id"] == "t-p1"
    assert orphans[0]["mast_mode"] == "FM-2.4"


def test_mast_unresolved_verdicts_preserved_until_resolved_fm2_5(tmp_path: Path) -> None:
    traces = tmp_path / "traces_verdicts"
    traces.mkdir()
    write_jsonl(
        traces / "verdicts.jsonl",
        [
            {
                "trial_id": "t-v",
                "event_type": "entailment_check",
                "claim_id": "clm-1",
                "verdict": "OVERREACH",
            },
            {
                "trial_id": "t-v",
                "event_type": "entailment_check",
                "claim_id": "clm-2",
                "verdict": "CONTRADICTED",
            },
            {
                "trial_id": "t-v",
                "event_type": "citation_context",
                "claim_id": "clm-3",
                "verdict": "CONTRADICTS",
            },
            # Draft write ignores clm-1 -> MUST NOT wipe clm-2 or clm-3!
            {"trial_id": "t-v", "event_type": "draft_write", "claim_id": "clm-1"},
            # Resolve clm-1 later
            {
                "trial_id": "t-v",
                "event_type": "entailment_check",
                "claim_id": "clm-1",
                "verdict": "SUPPORTED",
            },
            # Export still sees clm-2 and clm-3 unresolved!
            {"trial_id": "t-v", "event_type": "export_artifact"},
        ],
    )
    report = scan_mast_health(traces_dir=traces)
    ignored = [f for f in report["findings"] if f["code"] == "FM2_VERIFIER_IGNORED"]
    assert len(ignored) == 2
    assert all(f["mast_mode"] == "FM-2.5" for f in ignored)
    export_finding = ignored[1]
    remaining_ids = {item["claim_id"] for item in export_finding["details"]["unresolved_verdicts"]}
    assert remaining_ids == {"clm-2", "clm-3"}


def test_mast_post_edit_stale_verification_fm3_1(tmp_path: Path) -> None:
    traces_stale = tmp_path / "traces_stale"
    traces_stale.mkdir()
    write_jsonl(
        traces_stale / "stale.jsonl",
        [
            {"trial_id": "t-stale", "tool_name": "ri check all", "exit_code": 0},
            {
                "trial_id": "t-stale",
                "event_type": "draft_write",
                "tool_name": "edit_file",
                "target_path": "outputs/manuscript.md",
            },
            {"trial_id": "t-stale", "event_type": "task_complete", "exit_code": 0},
        ],
    )
    rep_stale = scan_mast_health(traces_dir=traces_stale)
    assert rep_stale["ok"] is False
    assert rep_stale["has_critical_fm3"] is True
    assert rep_stale["exit_code"] == int(ExitCode.GATE_BLOCKED)
    unver = [f for f in rep_stale["findings"] if f["code"] == "FM3_UNVERIFIED_COMPLETION"]
    assert len(unver) == 1
    assert unver[0]["mast_mode"] == "FM-3.1"
    assert unver[0]["details"]["stale_verification"] is True

    # Re-verifying AFTER the edit passes cleanly
    traces_fresh = tmp_path / "traces_fresh"
    traces_fresh.mkdir()
    write_jsonl(
        traces_fresh / "fresh.jsonl",
        [
            {"trial_id": "t-fresh", "tool_name": "ri check all", "exit_code": 0},
            {"trial_id": "t-fresh", "event_type": "draft_write", "tool_name": "edit_file"},
            {"trial_id": "t-fresh", "tool_name": "ri check all", "exit_code": 0},
            {"trial_id": "t-fresh", "event_type": "task_complete", "exit_code": 0},
        ],
    )
    rep_fresh = scan_mast_health(traces_dir=traces_fresh)
    assert rep_fresh["ok"] is True
    assert rep_fresh["findings"] == []


def test_mast_corrupt_workspace_stores_fail_closed_fm3_3(tmp_path: Path) -> None:
    ws = Workspace.init_workspace(tmp_path / "corrupt-ws", title="Corrupt Store Study")
    # Corrupt claims.jsonl with invalid JSON
    write_text_utf8(ws.claims_path, "{broken json line\n")
    report = scan_mast_health(ws)
    assert report["ok"] is False
    assert report["has_critical_fm3"] is True
    assert report["exit_code"] == int(ExitCode.GATE_BLOCKED)
    corrupt = [f for f in report["findings"] if f["code"] == "FM3_CORRUPT_WORKSPACE_DATA"]
    assert len(corrupt) == 1
    assert corrupt[0]["mast_mode"] == "FM-3.3"
    assert "claims.jsonl" in str(corrupt[0]["source_file"])


# ---------------------------------------------------------------------------
# 4. R23-040: Legacy migration search_log.jsonl PRISMA compatibility & .gitattributes
# ---------------------------------------------------------------------------


def test_migrate_legacy_search_log_prisma_flow_compatibility_and_gitattributes(
    tmp_path: Path,
) -> None:
    legacy_dir = tmp_path / "legacy-prisma"
    legacy_dir.mkdir()
    write_json(
        legacy_dir / "project.json",
        {
            "project": {"title": "Arama Günlüğü Test Projesi", "short_name": "arama-test"},
            "call": {"rules_file": "2209a-2026.json"},
        },
    )
    write_text_utf8(
        legacy_dir / "sources" / "search-log.md",
        "# Arama Günlüğü\n\n"
        "| Tarih | Veri tabanı | Query | Filtre | Sonuç | Taranan | Dahil | Not |\n"
        "| --- | --- | --- | --- | --- | --- | --- | --- |\n"
        "| 2026-10-15 | OpenAlex | nlp https://api.openalex.org?api_key=SECRETKEY999 "
        "| 2020-2026 | 120 | 80 | 5 | İlk tarama |\n"
        "| 2026-10-16 | Manuel Kartopu | citation snowball | - | 10 | 10 | 2 | Ek tarama |\n",
    )

    out_dir = tmp_path / "migrated-prisma"
    res = migrate_legacy(legacy_dir, out_dir=out_dir)
    assert res["ok"] is True, res["errors"]
    assert (out_dir / ".gitattributes").is_file()
    assert not (out_dir / "logs" / "search-history.jsonl").exists()
    assert (out_dir / "sources" / "search_log.jsonl").is_file()

    ws = Workspace.open(out_dir)
    entries = load_search_log(ws)
    assert len(entries) == 2
    assert entries[0].branch == "database_register"
    assert entries[0].raw_count == 120
    assert entries[0].dedup_count == 80
    assert entries[0].saved_count == 5
    assert "SECRETKEY999" not in (entries[0].query or "")
    assert entries[1].branch == "other_methods"
    assert entries[1].raw_count == 10

    # PRISMA flow count aggregator reads migrated sources/search_log.jsonl directly
    prisma_counts = compute_prisma_counts(ws)
    assert prisma_counts["database_register"]["records_identified"] == 120
    assert prisma_counts["other_methods"]["records_identified"] == 10

    # Privacy scan stays clean
    priv = scan_workspace_privacy(ws)
    assert priv["ok"] is True, priv["leaks"]


# ---------------------------------------------------------------------------
# 5. R23-029: CLI --stdin on bbt-import & trdizin-import + PRISMA human stdout
# ---------------------------------------------------------------------------


def test_bbt_import_stdin_and_error_guards_cli(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = Workspace.init_workspace(tmp_path / "bbt-stdin-ws", title="BBT Stdin Study")
    csl_payload = [
        {
            "id": "Yilmaz2025",
            "type": "article-journal",
            "title": "Türkçe Akademik Kaynak Doğrulama Yaklaşımı",
            "author": [{"family": "Yılmaz", "given": "Ayşe"}],
            "issued": {"date-parts": [[2025]]},
            "DOI": "10.5555/bbt.stdin.2025",
            "abstract": "Kısa Türkçe özet metni.",
        }
    ]
    # Include UTF-8 BOM to simulate PowerShell 5.1 UTF-8 piping
    monkeypatch.setattr(sys, "stdin", io.StringIO("\ufeff" + json.dumps(csl_payload)))

    code, env = _run_cli_json(
        capsys,
        [
            "interop",
            "bbt-import",
            "--stdin",
            "--save",
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert code == int(ExitCode.OK), env
    assert env["ok"] is True
    assert env["data"]["input_path"] == "stdin"
    assert env["data"]["saved_count"] == 1
    assert len(ws.load_catalog().sources) == 1

    # Conflicting --input and --stdin -> USAGE_ERROR
    code_conf, env_conf = _run_cli_json(
        capsys,
        [
            "interop",
            "bbt-import",
            "--input",
            "some.json",
            "--stdin",
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert code_conf == int(ExitCode.USAGE_ERROR)
    assert env_conf["errors"][0]["code"] == "CONFLICTING_INPUT"

    # Empty stdin -> USAGE_ERROR
    monkeypatch.setattr(sys, "stdin", io.StringIO("   "))
    code_empty, env_empty = _run_cli_json(
        capsys,
        ["interop", "bbt-import", "--stdin", "--workspace", str(ws.root), "--json"],
    )
    assert code_empty == int(ExitCode.USAGE_ERROR)
    assert env_empty["errors"][0]["code"] == "INVALID_CSL_JSON"


def test_trdizin_import_stdin_csv_and_json_cli(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = Workspace.init_workspace(tmp_path / "trd-stdin-ws", title="TR Dizin Stdin Study")

    # 1. Semicolon-delimited UTF-8 BOM CSV over --stdin
    csv_text = (
        "\ufeffTR Dizin ID;Başlık;Yazarlar;Yayın Yılı;Dergi Adı;DOI;Öz;Dil\n"
        "77101;Akademik Kanıt Zinciri;Demir, Ali;2025;Bilgisayar Dergisi;"
        "10.5555/trd.77101;Türkçe özet.;TUR\n"
    )
    monkeypatch.setattr(sys, "stdin", io.StringIO(csv_text))
    code_csv, env_csv = _run_cli_json(
        capsys,
        [
            "tr-discover",
            "trdizin-import",
            "--stdin",
            "--save",
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert code_csv == int(ExitCode.OK), env_csv
    assert env_csv["ok"] is True
    assert env_csv["data"]["input_path"] == "stdin"
    assert env_csv["data"]["imported_count"] == 1
    assert env_csv["data"]["saved_count"] == 1
    assert len(load_search_log(ws)) == 1

    # 2. JSON array payload over --input -
    json_rows = [
        {
            "TR Dizin ID": "77102",
            "Başlık": "İkinci Türkçe Çalışma",
            "Yazarlar": "Kaya, Selin",
            "Yayın Yılı": 2024,
            "Dergi Adı": "Eğitim Araştırmaları",
            "DOI": "10.5555/trd.77102",
            "Öz": "İkinci özet.",
            "Dil": "TUR",
        }
    ]
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(json_rows, ensure_ascii=False)))
    code_json, env_json = _run_cli_json(
        capsys,
        [
            "tr-discover",
            "trdizin-import",
            "--input",
            "-",
            "--save",
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert code_json == int(ExitCode.OK), env_json
    assert env_json["data"]["input_path"] == "stdin"
    assert env_json["data"]["saved_count"] == 1
    assert len(ws.load_catalog().sources) == 2

    # 3. Missing both --input and --stdin -> USAGE_ERROR
    code_miss, env_miss = _run_cli_json(
        capsys,
        ["tr-discover", "trdizin-import", "--json"],
    )
    assert code_miss == int(ExitCode.USAGE_ERROR)
    assert env_miss["errors"][0]["code"] == "MISSING_INPUT"


def test_export_prisma_flow_human_mode_omits_raw_svg_and_preserves_json_contract(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ws = Workspace.init_workspace(
        tmp_path / "prisma-stdout-ws",
        title="PRISMA Human Stdout Study",
        pack_id="literature-review",
        locale="en",
    )
    ws.save_catalog(
        SourceCatalog(
            sources=[
                SourceRecord(
                    source_id="src-p001",
                    citekey="Smith2025",
                    csl=CslItem(id="Smith2025", type="article-journal", title="Study One"),
                    identifiers=SourceIdentifiers(doi="10.1000/prisma.001"),
                    evidence_tier=EvidenceTier.L2_ABSTRACT_ONLY,
                    lifecycle_status="verified",
                    verification=SourceVerification(status=VerificationStatus.VERIFIED),
                )
            ]
        )
    )
    out_dir = tmp_path / "prisma_out"

    # Human mode (no --json): writes files and prints compact summary, NEVER raw <svg XML!
    rc_human = cli_main(
        [
            "export",
            "prisma-flow",
            "--format",
            "both",
            "--out",
            str(out_dir),
            "--workspace",
            str(ws.root),
        ]
    )
    human_out = capsys.readouterr().out
    assert rc_human == int(ExitCode.OK), human_out
    assert (out_dir / "prisma-flow.svg").is_file()
    assert (out_dir / "prisma-flow.mmd").is_file()
    assert "<svg" not in human_out
    assert "prisma-flow.svg" in human_out
    assert "svg_bytes:" in human_out

    # JSON mode (--json): preserves complete contract including raw svg & mermaid strings
    rc_json, env_json = _run_cli_json(
        capsys,
        [
            "export",
            "prisma-flow",
            "--format",
            "both",
            "--out",
            str(out_dir),
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert rc_json == int(ExitCode.OK), env_json
    assert env_json["ok"] is True
    assert "<svg" in str(env_json["data"]["svg"])
    assert "flowchart" in str(env_json["data"]["mermaid"])
    assert env_json["data"]["output_paths"]["svg"].endswith("prisma-flow.svg")
